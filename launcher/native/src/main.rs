#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod backend;
mod http;
mod storage;

use std::borrow::Cow;
use std::ptr::{null, null_mut};
use std::sync::mpsc;
use std::thread;

use serde::Deserialize;
use serde_json::{Value, json};
use tao::dpi::{LogicalSize, PhysicalSize};
use tao::event::{Event, WindowEvent};
use tao::event_loop::{ControlFlow, EventLoopBuilder, EventLoopProxy};
use tao::platform::windows::{IconExtWindows, WindowBuilderExtWindows};
use tao::window::{Icon, ResizeDirection, Theme, Window, WindowBuilder};
use windows_sys::Win32::Foundation::{CloseHandle, ERROR_ALREADY_EXISTS, GetLastError, HANDLE};
use windows_sys::Win32::System::Threading::CreateMutexW;
use windows_sys::Win32::UI::WindowsAndMessaging::{MessageBoxW, MB_ICONERROR, MB_OK};
use wry::http::{Request, Response, header::{CONTENT_TYPE, CONTENT_SECURITY_POLICY, X_CONTENT_TYPE_OPTIONS}};
use wry::{NewWindowResponse, WebContext, WebView, WebViewBuilder, WebViewBuilderExtWindows};

const SCHEME: &str = "dsor-launcher";
const HOST: &str = "dsor-launcher.localhost";
const PAGE: &str = "dsor-launcher://localhost/index.html";
const POLICY: &str = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'";

#[derive(Deserialize)]
struct Call {
    id: u32,
    method: String,
    #[serde(default)]
    argument: Value,
}

enum NativeEvent {
    Call(Call),
    Reply { id: u32, value: Value, minimize: bool },
    Game(bool),
}

enum Work {
    Call(Call),
    GameClosed,
}

struct MutexHandle(HANDLE);
impl Drop for MutexHandle {
    fn drop(&mut self) { unsafe { CloseHandle(self.0); } }
}

fn single_instance() -> Result<Option<MutexHandle>, std::io::Error> {
    let name: Vec<u16> = "Local\\DSORLauncherRust".encode_utf16().chain([0]).collect();
    unsafe {
        let handle = CreateMutexW(null(), 0, name.as_ptr());
        if handle.is_null() { return Err(std::io::Error::last_os_error()); }
        if GetLastError() == ERROR_ALREADY_EXISTS {
            CloseHandle(handle);
            return Ok(None);
        }
        Ok(Some(MutexHandle(handle)))
    }
}

fn error_box(message: &str) {
    let caption: Vec<u16> = "DSOR Launcher".encode_utf16().chain([0]).collect();
    let message: Vec<u16> = message.encode_utf16().chain([0]).collect();
    unsafe { MessageBoxW(null_mut(), message.as_ptr(), caption.as_ptr(), MB_OK | MB_ICONERROR); }
}

fn resource(request: Request<Vec<u8>>) -> Response<Cow<'static, [u8]>> {
    let asset: Option<(&str, &[u8])> = match request.uri().path() {
        "/" | "/index.html" => Some(("text/html; charset=utf-8", include_bytes!("../../ui/index.html"))),
        "/style.css" => Some(("text/css; charset=utf-8", include_bytes!("../../ui/style.css"))),
        "/translations.js" => Some(("text/javascript; charset=utf-8", include_bytes!("../../ui/translations.js"))),
        "/renderer.js" => Some(("text/javascript; charset=utf-8", include_bytes!("../../ui/renderer.js"))),
        "/assets/citadel.png" => Some(("image/png", include_bytes!("../../ui/assets/citadel.png"))),
        "/assets/icon.png" => Some(("image/png", include_bytes!("../../ui/assets/icon.png"))),
        "/assets/icon.ico" | "/favicon.ico" => Some(("image/x-icon", include_bytes!("../../ui/assets/icon.ico"))),
        _ => None,
    };
    let response = Response::builder().header(X_CONTENT_TYPE_OPTIONS, "nosniff").header(CONTENT_SECURITY_POLICY, POLICY);
    match asset {
        Some((kind, data)) => response.header(CONTENT_TYPE, kind).body(Cow::Borrowed(data)).unwrap(),
        None => response.status(404).body(Cow::Borrowed(&[][..])).unwrap(),
    }
}

fn reply(webview: &WebView, id: u32, response: Value) {
    let _ = webview.evaluate_script(&format!("window.dsorNativeReply?.({id}, {response});"));
}

fn ok(value: Value) -> Value { json!({"success":true, "value":value}) }

fn bad(error: backend::Fault) -> Value {
    json!({"success":false, "code":error.code, "status":error.status, "accountCreated":error.account_created})
}

fn background(proxy: EventLoopProxy<NativeEvent>, directory: std::path::PathBuf) -> mpsc::SyncSender<Work> {
    let (send, receive) = mpsc::sync_channel(20);
    let completion = send.clone();
    thread::spawn(move || {
        let mut state = backend::State::load(directory);
        while let Ok(work) = receive.recv() {
            match work {
                Work::GameClosed => {
                    state.active_game = false;
                    let _ = proxy.send_event(NativeEvent::Game(false));
                }
                Work::Call(call) => {
                    match state.handle(&call.method, call.argument) {
                        Ok(result) => {
                            let _ = proxy.send_event(NativeEvent::Reply {
                                id:call.id, value:ok(result.value), minimize:result.minimize,
                            });
                            if let Some(mut process) = result.child {
                                let _ = proxy.send_event(NativeEvent::Game(true));
                                let finished = completion.clone();
                                thread::spawn(move || { let _ = process.wait(); let _ = finished.send(Work::GameClosed); });
                            }
                        }
                        Err(error) => { let _ = proxy.send_event(NativeEvent::Reply { id:call.id, value:bad(error), minimize:false }); }
                    }
                }
            }
        }
    });
    send
}

fn geometry(window: &Window, action: &str) -> bool {
    if let Some(direction) = action.strip_prefix("resize-") {
        let direction = match direction {
            "n" => ResizeDirection::North, "s" => ResizeDirection::South,
            "e" => ResizeDirection::East, "w" => ResizeDirection::West,
            "ne" => ResizeDirection::NorthEast, "nw" => ResizeDirection::NorthWest,
            "se" => ResizeDirection::SouthEast, "sw" => ResizeDirection::SouthWest,
            _ => return false,
        };
        if !window.is_maximized() { let _ = window.drag_resize_window(direction); }
    } else {
        match action {
            "minimize" => window.set_minimized(true),
            "maximize" => window.set_maximized(!window.is_maximized()),
            "drag" => { let _ = window.drag_window(); }
            "close" => return true,
            _ => {}
        }
    }
    false
}

fn run() -> Result<(), Box<dyn std::error::Error>> {
    let Some(_owned) = single_instance()? else { return Ok(()); };
    let directory = storage::user_data();
    std::fs::create_dir_all(&directory)?;
    let loop_ = EventLoopBuilder::<NativeEvent>::with_user_event().build();
    let window_icon = Icon::from_resource(1, None).ok();
    let taskbar_icon = Icon::from_resource(1, Some(PhysicalSize::new(256, 256))).ok();
    let window = WindowBuilder::new().with_title("DSOR Launcher").with_theme(Some(Theme::Dark))
        .with_window_icon(window_icon).with_taskbar_icon(taskbar_icon)
        .with_decorations(false).with_visible(false)
        .with_inner_size(LogicalSize::new(1180.0, 746.0))
        .with_min_inner_size(LogicalSize::new(920.0, 620.0)).build(&loop_)?;
    let worker = background(loop_.create_proxy(), directory.clone());
    let bridge = loop_.create_proxy();
    let mut context = WebContext::new(Some(directory.join("NativeWebView2")));
    let webview = WebViewBuilder::new_with_web_context(&mut context)
        .with_background_color((16, 16, 19, 255))
        .with_default_context_menus(false)
        .with_https_scheme(true)
        .with_custom_protocol(SCHEME.into(), |_, request| resource(request))
        .with_navigation_handler(|url| url == PAGE || url == format!("https://{HOST}/index.html"))
        .with_new_window_req_handler(|_, _| NewWindowResponse::Deny)
        .with_initialization_script_for_main_only(include_str!("ipc.js"), true)
        .with_ipc_handler(move |request| {
            if request.uri().host() != Some(HOST) || request.body().len() > 8192 { return; }
            if let Ok(call) = serde_json::from_str::<Call>(request.body()) { let _ = bridge.send_event(NativeEvent::Call(call)); }
        })
        .with_url(PAGE).build(&window)?;
    window.set_visible(true);
    window.set_focus();

    loop_.run(move |event, _, control| {
        *control = ControlFlow::Wait;
        match event {
            Event::WindowEvent { event: WindowEvent::CloseRequested, .. } => *control = ControlFlow::Exit,
            Event::UserEvent(NativeEvent::Call(call)) => match call.method.as_str() {
                "windowCommand" => {
                    reply(&webview, call.id, ok(Value::Null));
                    if geometry(&window, call.argument.as_str().unwrap_or_default()) { *control = ControlFlow::Exit; }
                }
                "chooseClient" => {
                    let file = rfd::FileDialog::new().set_parent(&window).add_filter("Windows executable", &["exe"]).pick_file();
                    let value = match file {
                        None => ok(json!("")),
                        Some(path) if backend::client_ready(&path.to_string_lossy()) => ok(json!(path)),
                        _ => bad(backend::Fault::new("clientMissing")),
                    };
                    reply(&webview, call.id, value);
                }
                _ => {
                    let id = call.id;
                    if worker.try_send(Work::Call(call)).is_err() {
                        reply(&webview, id, bad(backend::Fault::new("busy")));
                    }
                }
            },
            Event::UserEvent(NativeEvent::Reply { id, value, minimize }) => {
                reply(&webview, id, value);
                if minimize { window.set_minimized(true); }
            }
            Event::UserEvent(NativeEvent::Game(running)) => {
                let _ = webview.evaluate_script(&format!("window.dsorNativeGame?.({running});"));
            }
            _ => {}
        }
    });
}

fn main() {
    if let Err(error) = run() {
        error_box(&format!("Launcher açılamadı / Launcher could not start.\nMicrosoft Edge WebView2 Runtime gerekli / is required.\n\n{error}"));
    }
}

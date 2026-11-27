use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::env;
use std::fs::{self, File};
use std::io::Read;
use std::net::Ipv6Addr;
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::{http, storage};

const LANGUAGES: [&str; 20] = ["ar","bg","cs","de","el","en","es","fa","fr","hu","it","ko","pl","pt","ro","ru","sk","tr","tw","zh"];
const RESOLUTIONS: [&str; 5] = ["1024x768","1280x720","1600x900","1920x1080","2560x1440"];
const CLIENT_NAMES: [&str; 2] = ["dro_client64.exe", "dro_client.exe"];

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Fault {
    pub code: &'static str,
    pub status: u32,
    pub account_created: bool,
}

impl Fault {
    pub fn new(code: &'static str) -> Self { Self { code, status: 0, account_created: false } }
}
pub type Result<T> = std::result::Result<T, Fault>;

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
struct Settings {
    server: String,
    client: String,
    language: String,
    resolution: String,
    minimize_on_play: bool,
}

impl Settings {
    fn read(input: &Value, defaults: &Self) -> Result<Self> {
        let field = |name: &str| input.get(name).and_then(Value::as_str);
        Ok(Self {
            server: http::address(field("server").unwrap_or(&defaults.server))?,
            client: field("client").map(str::trim).unwrap_or(&defaults.client).to_string(),
            language: field("language").filter(|l| LANGUAGES.contains(l)).unwrap_or(&defaults.language).to_string(),
            resolution: field("resolution").filter(|r| RESOLUTIONS.contains(r)).unwrap_or(&defaults.resolution).to_string(),
            minimize_on_play: input.get("minimizeOnPlay").and_then(Value::as_bool).unwrap_or(defaults.minimize_on_play),
        })
    }
}

fn defaults() -> Settings {
    let mut found = Settings {
        server: "http://127.0.0.1:8080".into(),
        client: String::new(),
        language: "tr".into(),
        resolution: "1280x720".into(),
        minimize_on_play: true,
    };
    let mut roots = Vec::new();
    for start in [env::current_exe().ok().and_then(|p| p.parent().map(Path::to_path_buf)), env::current_dir().ok()].into_iter().flatten() {
        for root in start.ancestors().take(7) {
            let root = root.to_path_buf();
            if !roots.contains(&root) { roots.push(root); }
        }
    }
    'search: for root in &roots {
        for directory in [root.clone(), root.join("DSO_CLIENT_2019")] {
            let path = directory.join("launcher-client.json");
            let Some(document) = fs::read(path).ok().and_then(|data| serde_json::from_slice::<Value>(&data).ok()) else { continue };
            let Some(server) = document["settings"]["server_url"].as_str().and_then(|s| http::address(s).ok()) else { continue };
            found.server = server;
            if let Some(language) = document["settings"]["language"].as_str().filter(|l| LANGUAGES.contains(l)) {
                found.language = language.to_string();
            }
            if let Some(client) = document["settings"]["client_path"].as_str().filter(|p| client_ready(p)) {
                found.client = client.to_string();
            }
            break 'search;
        }
    }
    if found.client.is_empty() {
        let mut folders = Vec::new();
        for root in roots {
            folders.extend([
                root.join("data/release225_extracted/client_unpacked/dlcache"), root.clone(),
                root.join("dlcache"), root.join("DSO_CLIENT_2019/dlcache"), root.join("DSOClient/dlcache"),
            ]);
        }
        folders.push(env::temp_dir().join("DSOClient/dlcache"));
        'clients: for folder in folders {
            for name in CLIENT_NAMES {
                let path = folder.join(name).to_string_lossy().into_owned();
                if client_ready(&path) {
                    found.client = path;
                    break 'clients;
                }
            }
        }
    }
    found
}

pub fn client_ready(input: &str) -> bool {
    let path = Path::new(input);
    if input.len() > 1024 || !path.is_absolute()
        || !path.file_name().and_then(|name| name.to_str())
              .is_some_and(|name| CLIENT_NAMES.iter().any(|n| name.eq_ignore_ascii_case(n))) {
        return false;
    }
    let mut magic = [0u8; 2];
    if File::open(path).and_then(|mut f| f.read_exact(&mut magic)).is_err() || &magic != b"MZ" {
        return false;
    }
    path.parent().is_some_and(|folder| {
        folder.join("export_win32/db/static.db4").is_file() || folder.join("global/export_win32/db/static.db4").is_file()
    })
}

fn now() -> f64 { SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs_f64() }

#[derive(Clone, Deserialize, Serialize)]
struct Session {
    session_id: String,
    account_id: u64,
    username: String,
    expires_at: f64,
}

#[derive(Clone, Deserialize, Serialize)]
struct Launch {
    host: String,
    gateway_port: u16,
    chat_port: u16,
    instance_id: u32,
}

#[derive(Deserialize, Serialize)]
struct Authorization {
    #[serde(default)]
    server: String,
    session: Session,
    launch: Launch,
}

impl Authorization {
    fn read(document: Value, server: &str) -> Result<Self> {
        let invalid = || Fault::new("invalidResponse");
        let mut auth: Self = serde_json::from_value(document).map_err(|_| invalid())?;
        let id = &auth.session.session_id;
        let host = auth.launch.host.trim_start_matches('[').trim_end_matches(']');
        let valid_host = host.parse::<std::net::IpAddr>().is_ok()
            || (!host.is_empty() && host.len() <= 253 && host.as_bytes().first().is_some_and(u8::is_ascii_alphanumeric)
                && host.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'.'));
        if !(32..=36).contains(&id.len()) || !id.bytes().all(|b| b.is_ascii_hexdigit() || b == b'-')
            || auth.session.username.is_empty() || auth.session.account_id == 0
            || auth.session.expires_at <= now() || !valid_host
            || auth.launch.gateway_port == 0 || auth.launch.chat_port == 0 {
            return Err(invalid());
        }
        auth.launch.host = host.to_string();
        auth.server = server.to_string();
        Ok(auth)
    }

    fn public(&self) -> Value {
        json!({ "username": self.session.username, "expiresAt": self.session.expires_at })
    }
}

pub struct State {
    directory: PathBuf,
    settings: Settings,
    auth: Option<Authorization>,
    remember: bool,
    pub active_game: bool,
}

pub struct Reply {
    pub value: Value,
    pub child: Option<Child>,
    pub minimize: bool,
}

impl Reply {
    fn plain(value: Value) -> Self { Self { value, child: None, minimize: false } }
}

impl State {
    pub fn load(directory: PathBuf) -> Self {
        let defaults = defaults();
        let settings = fs::read(directory.join("settings.json")).ok().and_then(|data| serde_json::from_slice(&data).ok())
            .and_then(|value| Settings::read(&value, &defaults).ok()).unwrap_or(defaults);
        let session = directory.join("native-session.bin");
        let auth = fs::read(&session).ok().and_then(|data| storage::protect(&data, true).ok())
            .and_then(|mut data| {
                let result = serde_json::from_slice::<Value>(&data).ok();
                data.fill(0);
                result
            }).filter(|value| value["server"].as_str() == Some(settings.server.as_str()))
            .and_then(|value| Authorization::read(value, &settings.server).ok());
        if auth.is_none() { let _ = fs::remove_file(session); }
        let remember = auth.is_some();
        Self { directory, settings, auth, remember, active_game: false }
    }

    fn account(&self) -> Option<&Authorization> {
        self.auth.as_ref().filter(|auth| auth.session.expires_at > now())
    }

    fn account_json(&self) -> Value { self.account().map(Authorization::public).unwrap_or(Value::Null) }

    fn view(&self) -> Value {
        json!({
            "settings": self.settings, "account": self.account_json(), "version": env!("CARGO_PKG_VERSION"),
            "game": self.active_game, "clientReady": client_ready(&self.settings.client), "canRemember": true
        })
    }

    fn clear_session(&self) { let _ = fs::remove_file(self.directory.join("native-session.bin")); }

    fn clear_auth(&mut self) {
        self.auth = None;
        self.remember = false;
        self.clear_session();
    }

    fn persist_session(&mut self) -> bool {
        let stored = if self.remember {
            self.account().and_then(|session| {
                let mut plain = serde_json::to_vec(session).ok()?;
                let encrypted = storage::protect(&plain, false);
                plain.fill(0);
                storage::atomic_write(&self.directory.join("native-session.bin"), &encrypted.ok()?, None).ok()
            }).is_some()
        } else { false };
        if !stored { self.remember = false; self.clear_session(); }
        stored
    }

    fn save_settings(&mut self, next: Settings) -> Result<()> {
        let body = serde_json::to_vec_pretty(&next).map_err(|_| Fault::new("requestFailed"))?;
        storage::atomic_write(&self.directory.join("settings.json"), &body, None).map_err(|_| Fault::new("requestFailed"))?;
        self.settings = next;
        Ok(())
    }

    fn auth_flow(&mut self, details: Value, registering: bool) -> Result<Value> {
        let username = details["username"].as_str().unwrap_or_default().trim();
        let password = details["password"].as_str().unwrap_or_default();
        if username.is_empty() || password.is_empty() { return Err(Fault::new("fields")); }
        if username.len() > 24 || (registering && (username.len() < 3
            || !username.as_bytes()[0].is_ascii_alphanumeric()
            || !username.bytes().all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b)))) {
            return Err(Fault::new("invalidAccount"));
        }
        let pwd_chars = password.chars().count();
        if pwd_chars > 256 || (registering && pwd_chars < 6) { return Err(Fault::new("invalidPassword")); }
        let data = || json!({"username":username, "password":password});
        if registering { http::request(&self.settings.server, "register", Some(data()))?; }
        let result = http::request(&self.settings.server, "login", Some(data()))
            .and_then(|value| Authorization::read(value, &self.settings.server));
        self.auth = Some(result.map_err(|mut err| { err.account_created = registering; err })?);
        let requested = details["remember"].as_bool() == Some(true);
        self.remember = requested;
        let saved = self.persist_session();
        Ok(json!({"account":self.account_json(), "canRemember": !requested || saved}))
    }

    fn play(&mut self) -> Result<Reply> {
        if self.active_game { return Err(Fault::new("gameRunning")); }
        let session_id = self.account().ok_or(Fault::new("expired"))?.session.session_id.clone();
        if !client_ready(&self.settings.client) { return Err(Fault::new("clientMissing")); }
        storage::prepare_game_settings(Path::new(&self.settings.client)).map_err(|_| Fault::new("gameSettingsFailed"))?;
        let document = match http::request(&self.settings.server, "refresh", Some(json!({"session_id":session_id}))) {
            Err(error) if error.status == 401 => { self.clear_auth(); return Err(Fault::new("expired")); }
            other => other?,
        };
        let auth = Authorization::read(document, &self.settings.server)?;
        self.auth = Some(auth);
        self.persist_session();
        let auth = self.auth.as_ref().unwrap();
        let launch = &auth.launch;
        let host = if launch.host.parse::<Ipv6Addr>().is_ok() { format!("[{}]",launch.host) } else { launch.host.clone() };
        let address = format!("{host}:{}", launch.gateway_port);
        let (width,height) = self.settings.resolution.split_once('x').unwrap_or(("1280","720"));
        let executable = Path::new(&self.settings.client);
        let process = Command::new(executable).current_dir(executable.parent().ok_or(Fault::new("clientMissing"))?)
            .args(["-ip", &address, "-uid", &auth.session.account_id.to_string(), "-accid", &auth.session.account_id.to_string(),
                "-sid", &auth.session.session_id, "-w", width, "-h", height, "-language", &self.settings.language,
                "-serverlanguage", &self.settings.language, "-instanceid", &launch.instance_id.to_string(),
                "-bica", &launch.host, "-bicp", &launch.chat_port.to_string(), "-standalone"])
            .creation_flags(0x0000_0200)
            .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null())
            .spawn().map_err(|_| Fault::new("launchFailed"))?;
        self.active_game = true;
        Ok(Reply { value: json!({"account":self.account_json(), "running":true}),
            child: Some(process), minimize: self.settings.minimize_on_play })
    }

    pub fn handle(&mut self, command: &str, value: Value) -> Result<Reply> {
        let result = match command {
            "state" => self.view(),
            "status" => {
                let state = http::request(value.as_str().unwrap_or(&self.settings.server), "status", None)?;
                if state["service"].as_str() != Some("dso-account-service") { return Err(Fault::new("invalidResponse")); }
                json!({"registrationOpen":state["registration_open"].as_bool().unwrap_or_default()})
            }
            "save" => {
                let next = Settings::read(&value, &self.settings)?;
                if !next.client.is_empty() && !client_ready(&next.client) { return Err(Fault::new("clientMissing")); }
                let server_changed = next.server != self.settings.server;
                if self.active_game && server_changed { return Err(Fault::new("gameRunning")); }
                self.save_settings(next)?;
                if server_changed { self.clear_auth(); }
                self.view()
            }
            "language" => {
                self.save_settings(Settings::read(&json!({"language":value}), &self.settings)?)?;
                json!(self.settings.language)
            }
            "login" | "register" => self.auth_flow(value, command == "register")?,
            "play" => return self.play(),
            "logout" => {
                if self.active_game { return Err(Fault::new("gameRunning")); }
                if let Some(old) = self.auth.take() {
                    let _ = http::request(&old.server, "logout", Some(json!({"session_id":old.session.session_id})));
                }
                self.clear_auth();
                Value::Null
            }
            "password" => {
                if self.active_game { return Err(Fault::new("gameRunning")); }
                let name = &self.account().ok_or(Fault::new("expired"))?.session.username;
                let pass = value["password"].as_str().unwrap_or_default();
                let next = value["newPassword"].as_str().unwrap_or_default();
                if pass.is_empty() || pass.chars().count() > 256 || !(6..=256).contains(&next.chars().count()) {
                    return Err(Fault::new("invalidPassword"));
                }
                http::request(&self.settings.server, "password", Some(json!({"username":name,"password":pass,"new_password":next})))?;
                self.clear_auth();
                Value::Null
            }
            _ => return Err(Fault::new("requestFailed")),
        };
        Ok(Reply::plain(result))
    }
}

use std::ffi::c_void;
use std::ptr::{null, null_mut};
use serde_json::Value;
use url::{Host, Url};
use windows_sys::Win32::Networking::WinHttp::*;

use crate::backend::{Fault, Result};

struct Handle(*mut c_void);

impl Handle {
    fn new(handle: *mut c_void) -> Result<Self> {
        if handle.is_null() { Err(Fault::new("offline")) } else { Ok(Self(handle)) }
    }
}

impl Drop for Handle {
    fn drop(&mut self) {
        unsafe { WinHttpCloseHandle(self.0); }
    }
}

fn wide(value: &str) -> Vec<u16> {
    value.encode_utf16().chain([0]).collect()
}

pub fn address(raw: &str) -> Result<String> {
    let input = raw.trim();
    let invalid = || Fault::new("invalidServer");
    if input.is_empty() || input.len() > 253 || input.chars().any(|c| c.is_whitespace() || c == '\\') {
        return Err(invalid());
    }
    let has_scheme = input.contains("://");
    let supplied = if has_scheme { input.to_string() }
        else if input.parse::<std::net::Ipv6Addr>().is_ok() { format!("http://[{input}]") }
        else { format!("http://{input}") };
    let mut url = Url::parse(&supplied).map_err(|_| invalid())?;
    if !matches!(url.scheme(), "http" | "https") || url.host().is_none()
        || !url.username().is_empty() || url.password().is_some() || url.path() != "/"
        || url.query().is_some() || url.fragment().is_some() {
        return Err(invalid());
    }
    if !has_scheme && url.port().is_none() {
        let authority = input.trim_end_matches('/');
        let explicit = if authority.starts_with('[') { authority.contains("]:") }
            else { authority.matches(':').count() == 1 };
        if !explicit { url.set_port(Some(8080)).map_err(|_| invalid())?; }
    }
    Ok(url.origin().ascii_serialization())
}

fn status_fault(operation: &str, status: u32) -> Fault {
    let code = match (operation, status) {
        (_, 429) => "rateLimited",
        ("register", 400) => "invalidAccount",
        ("register", 403) => "registrationClosed",
        ("register", 409) => "usernameTaken",
        ("login" | "password", 401 | 403) => "invalidCredentials",
        ("password", 400) => "invalidPassword",
        _ => "requestFailed",
    };
    Fault { code, status, account_created: false }
}

pub fn request(server: &str, operation: &str, body: Option<Value>) -> Result<Value> {
    let url = Url::parse(&address(server)?).map_err(|_| Fault::new("invalidServer"))?;
    let host = match url.host().unwrap() {
        Host::Domain(value) => value.to_string(),
        Host::Ipv4(value) => value.to_string(),
        Host::Ipv6(value) => value.to_string(),
    };
    let server_name = wide(&host);
    let agent = wide("DSORLauncher/2");
    let uri = wide(&format!("/api/{operation}"));
    let method = wide(if body.is_some() { "POST" } else { "GET" });
    let headers = wide("Content-Type: application/json\r\n");
    let data = body.map(|value| serde_json::to_vec(&value).unwrap_or_default()).unwrap_or_default();
    let error = || Fault::new("offline");
    unsafe {
        let session = Handle::new(WinHttpOpen(
            agent.as_ptr(), WINHTTP_ACCESS_TYPE_AUTOMATIC_PROXY, null(), null(), 0,
        ))?;
        if WinHttpSetTimeouts(session.0, 7000, 7000, 7000, 7000) == 0 {
            return Err(error());
        }
        let conn = Handle::new(WinHttpConnect(session.0, server_name.as_ptr(), url.port_or_known_default().unwrap(), 0))?;
        let request = Handle::new(WinHttpOpenRequest(
            conn.0, method.as_ptr(), uri.as_ptr(), null(), null(), null(),
            if url.scheme() == "https" { WINHTTP_FLAG_SECURE } else { 0 },
        ))?;
        let mut policy = WINHTTP_OPTION_REDIRECT_POLICY_NEVER;
        if WinHttpSetOption(request.0, WINHTTP_OPTION_REDIRECT_POLICY, (&mut policy as *mut u32).cast(), 4) == 0 {
            return Err(error());
        }
        let (header, header_len, content) = if data.is_empty() {
            (null(), 0, null())
        } else {
            (headers.as_ptr(), (headers.len() - 1) as u32, data.as_ptr().cast())
        };
        if WinHttpSendRequest(request.0, header, header_len, content, data.len() as u32, data.len() as u32, 0) == 0
            || WinHttpReceiveResponse(request.0, null_mut()) == 0 {
            return Err(error());
        }
        let mut status = 0u32;
        let mut size = 4u32;
        if WinHttpQueryHeaders(
            request.0, WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER,
            null(), (&mut status as *mut u32).cast(), &mut size, null_mut(),
        ) == 0 {
            return Err(error());
        }
        if !(200..300).contains(&status) {
            return Err(status_fault(operation, status));
        }
        let mut response = Vec::new();
        let mut block = [0u8; 4096];
        loop {
            let mut received = 0u32;
            if WinHttpReadData(request.0, block.as_mut_ptr().cast(), block.len() as u32, &mut received) == 0 {
                return Err(error());
            }
            if received == 0 { break; }
            response.extend_from_slice(&block[..received as usize]);
            if response.len() > 65536 { return Err(Fault::new("invalidResponse")); }
        }
        let parsed: Value = serde_json::from_slice(&response).map_err(|_| Fault::new("invalidResponse"))?;
        if !parsed.is_object() { return Err(Fault::new("invalidResponse")); }
        Ok(parsed)
    }
}

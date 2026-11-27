use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::ptr::{null, null_mut};
use std::sync::atomic::{AtomicU64, Ordering};

use quick_xml::{Reader, events::Event};
use windows_sys::Win32::Foundation::LocalFree;
use windows_sys::Win32::Security::Cryptography::{
    CRYPT_INTEGER_BLOB, CRYPTPROTECT_UI_FORBIDDEN, CryptProtectData, CryptUnprotectData,
};

const DEFAULT_GAME_SETTINGS: &[u8] = include_bytes!("../../game-settings.xml");
const NOTICES: &str = "newEquipmentNotifications";
static WRITE_ID: AtomicU64 = AtomicU64::new(0);

pub fn user_data() -> PathBuf {
    std::env::var_os("APPDATA").map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir).join("DSOR Launcher")
}

pub fn atomic_write(path: &Path, bytes: &[u8], expected: Option<&[u8]>) -> io::Result<()> {
    let parent = path.parent().ok_or(io::Error::new(io::ErrorKind::InvalidInput, "No parent directory"))?;
    fs::create_dir_all(parent)?;
    let sequence = WRITE_ID.fetch_add(1, Ordering::Relaxed);
    let temporary = parent.join(format!(".dsor-{}-{sequence}.tmp", std::process::id()));
    let mut file = OpenOptions::new().write(true).create_new(true).open(&temporary)?;
    let result = (|| {
        let written = file.write_all(bytes);
        drop(file);
        written?;
        if let Some(previous) = expected
            && fs::read(path)? != previous {
            return Err(io::Error::other("File changed while being read"));
        }
        fs::rename(&temporary, path)
    })();
    if result.is_err() { let _ = fs::remove_file(temporary); }
    result
}

pub fn protect(bytes: &[u8], decrypt: bool) -> io::Result<Vec<u8>> {
    let length: u32 = bytes.len().try_into().map_err(io::Error::other)?;
    let input = CRYPT_INTEGER_BLOB { cbData: length, pbData: bytes.as_ptr().cast_mut() };
    let mut output = CRYPT_INTEGER_BLOB { cbData: 0, pbData: null_mut() };
    unsafe {
        let passed = if decrypt {
            CryptUnprotectData(&input, null_mut(), null(), null(), null(), CRYPTPROTECT_UI_FORBIDDEN, &mut output)
        } else {
            CryptProtectData(&input, null(), null(), null(), null(), CRYPTPROTECT_UI_FORBIDDEN, &mut output)
        };
        if passed == 0 { return Err(io::Error::last_os_error()); }
        if output.pbData.is_null() { return Err(io::Error::other("Empty encrypted data")); }
        let result = std::slice::from_raw_parts(output.pbData, output.cbData as usize).to_vec();
        if decrypt { std::ptr::write_bytes(output.pbData, 0, output.cbData as usize); }
        LocalFree(output.pbData.cast());
        Ok(result)
    }
}

fn disable_notifications(xml: &str) -> io::Result<String> {
    let invalid = || io::Error::new(io::ErrorKind::InvalidData, "Invalid game settings XML");
    let eol = if xml.contains("\r\n") { "\r\n" } else { "\n" };
    let mut edits = Vec::new();
    let mut reader = Reader::from_str(xml);
    let mut depth = 0;
    let mut root = false;
    let mut gameplay = false;
    let mut root_end = None;
    let mut empty_root = None;
    loop {
        let start = reader.buffer_position() as usize;
        let event = reader.read_event().map_err(io::Error::other)?;
        let end = reader.buffer_position() as usize;
        match &event {
            Event::Start(tag) | Event::Empty(tag) => {
                let empty = matches!(event, Event::Empty(_));
                if depth == 0 {
                    if root || tag.name().as_ref() != b"Settings" { return Err(invalid()); }
                    root = true;
                    if empty { empty_root = Some(end - 2); }
                } else if depth == 1 && tag.name().as_ref() == b"Gameplay" {
                    gameplay = true;
                    let mut found = false;
                    for attribute in tag.attributes() {
                        let field = attribute.map_err(io::Error::other)?;
                        if field.key.as_ref() == NOTICES.as_bytes() {
                            found = true;
                            if field.value.as_ref() == b"false" { continue; }
                            let position = (field.value.as_ptr() as usize)
                                .checked_sub(xml.as_ptr() as usize).ok_or_else(invalid)?;
                            if position < start || position + field.value.len() > end { return Err(invalid()); }
                            edits.push((position, position + field.value.len(), "false".to_string()));
                        }
                    }
                    if !found {
                        let suffix = if empty { 2 } else { 1 };
                        let position = xml[..end - suffix].trim_end().len();
                        edits.push((position, position, format!(" {NOTICES}=\"false\"")));
                    }
                }
                if !empty { depth += 1; }
            }
            Event::End(_) => {
                if depth == 0 { return Err(invalid()); }
                depth -= 1;
                if depth == 0 { root_end = Some(start); }
            }
            Event::Eof => break,
            _ => {}
        }
    }
    if !root || depth != 0 { return Err(invalid()); }
    if !gameplay {
        let tag = format!("    <Gameplay {NOTICES}=\"false\" />");
        if let Some(position) = empty_root {
            edits.push((position, position + 2, format!(">{eol}{tag}{eol}</Settings>")));
        } else {
            let position = root_end.ok_or_else(invalid)?;
            let separator = if xml[..position].ends_with(eol) { "" } else { eol };
            edits.push((position, position, format!("{separator}{tag}{eol}")));
        }
    }
    let mut result = xml.to_string();
    for (from, to, value) in edits.into_iter().rev() { result.replace_range(from..to, &value); }
    Ok(result)
}

pub fn prepare_game_settings(client: &Path) -> io::Result<()> {
    let temp = std::env::var_os("TEMP").map(PathBuf::from).unwrap_or_else(std::env::temp_dir);
    let temporary_settings = temp.join("DSOClient").join("settings.xml");
    prepare_at(&temporary_settings, true)?;

    if let Some(client_directory) = client.parent() {
        let client_settings = client_directory.join("settings.xml");
        if client_settings != temporary_settings {
            prepare_at(&client_settings, false)?;
        }
    }
    Ok(())
}

fn prepare_at(path: &Path, create_if_missing: bool) -> io::Result<()> {
    let original = match fs::read(path) {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == io::ErrorKind::NotFound && !create_if_missing => return Ok(()),
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            let parent = path
                .parent()
                .ok_or(io::Error::new(io::ErrorKind::InvalidInput, "No parent directory"))?;
            fs::create_dir_all(parent)?;
            match OpenOptions::new().write(true).create_new(true).open(path) {
                Ok(mut file) => return file.write_all(DEFAULT_GAME_SETTINGS),
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists => fs::read(path)?,
                Err(e) => return Err(e),
            }
        }
        Err(error) => return Err(error),
    };
    let xml = std::str::from_utf8(&original).map_err(io::Error::other)?;
    let updated = disable_notifications(xml)?;
    if updated == xml { return Ok(()); }
    atomic_write(path, updated.as_bytes(), Some(&original))
}

use std::env;
use std::fs;
use std::path::PathBuf;

fn push_res_entry(out: &mut Vec<u8>, res_type: u16, res_id: u16, data: &[u8]) {
    out.extend_from_slice(&(data.len() as u32).to_le_bytes());
    out.extend_from_slice(&32u32.to_le_bytes()); // HeaderSize
    out.extend_from_slice(&0xFFFFu16.to_le_bytes());
    out.extend_from_slice(&res_type.to_le_bytes());
    out.extend_from_slice(&0xFFFFu16.to_le_bytes());
    out.extend_from_slice(&res_id.to_le_bytes());
    out.extend_from_slice(&0u32.to_le_bytes()); // DataVersion
    out.extend_from_slice(&0x1030u16.to_le_bytes()); // MemoryFlags: MOVEABLE | PURE | DISCARDABLE
    out.extend_from_slice(&0x0409u16.to_le_bytes()); // LanguageId: en-US
    out.extend_from_slice(&0u32.to_le_bytes()); // Version
    out.extend_from_slice(&0u32.to_le_bytes()); // Characteristics
    out.extend_from_slice(data);
    while out.len() % 4 != 0 {
        out.push(0);
    }
}

fn build_icon_res(ico: &[u8]) -> Vec<u8> {
    assert!(ico.len() >= 6, "invalid icon file");
    let kind = u16::from_le_bytes([ico[2], ico[3]]);
    let count = u16::from_le_bytes([ico[4], ico[5]]) as usize;
    assert_eq!(kind, 1, "expected ICO resource");
    assert!(count > 0 && ico.len() >= 6 + count * 16, "truncated ICO directory");

    let mut res = Vec::with_capacity(ico.len() + 256);
    // Standard Win32 .res file header (empty 32-byte resource entry)
    res.extend_from_slice(&[
        0x00, 0x00, 0x00, 0x00, 0x20, 0x00, 0x00, 0x00,
        0xFF, 0xFF, 0x00, 0x00, 0xFF, 0xFF, 0x00, 0x00,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    ]);

    let mut group = Vec::with_capacity(6 + count * 14);
    group.extend_from_slice(&ico[..6]);

    for i in 0..count {
        let entry = &ico[6 + i * 16..6 + (i + 1) * 16];
        let size = u32::from_le_bytes([entry[8], entry[9], entry[10], entry[11]]) as usize;
        let offset = u32::from_le_bytes([entry[12], entry[13], entry[14], entry[15]]) as usize;
        let end = offset.checked_add(size).expect("ICO entry overflow");
        assert!(end <= ico.len(), "ICO entry out of bounds");

        let icon_id = (i + 1) as u16;
        group.extend_from_slice(&entry[..12]);
        group.extend_from_slice(&icon_id.to_le_bytes());

        // RT_ICON = 3
        push_res_entry(&mut res, 3, icon_id, &ico[offset..end]);
    }

    // RT_GROUP_ICON = 14
    push_res_entry(&mut res, 14, 1, &group);
    res
}

fn main() {
    let manifest_dir = PathBuf::from(env::var_os("CARGO_MANIFEST_DIR").unwrap());
    let ico_path = manifest_dir.join("../ui/assets/icon.ico");
    println!("cargo:rerun-if-changed={}", ico_path.display());

    if env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows") {
        let ico = fs::read(&ico_path).expect("failed to read ../ui/assets/icon.ico");
        let res = build_icon_res(&ico);
        let out_dir = PathBuf::from(env::var_os("OUT_DIR").unwrap());
        let res_path = out_dir.join("app_icon.res");
        fs::write(&res_path, res).expect("failed to write app_icon.res");
        println!("cargo:rustc-link-arg={}", res_path.display());
    }
}

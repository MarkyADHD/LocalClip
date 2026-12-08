fn main() {
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows") {
        let mut res = winresource::WindowsResource::new();
        res.set_icon_with_id("../assets/localclip.ico", "1");
        // The code signing service only signs files whose product name is the project's name.
        res.set("ProductName", "LocalClip");
        res.set("FileDescription", "LocalClip");
        // Antivirus heuristics score an exe with no publisher details as riskier.
        res.set("CompanyName", "LocalClip");
        res.set("LegalCopyright", "Copyright (C) 2026 LocalClip contributors, AGPL-3.0");
        res.compile().unwrap();
    }
}

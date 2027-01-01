//! ColorOS clipboard v1200. Retain formatting only when it represents the
//! accompanying text. Never forward URLs, external images, hidden attributes,
//! Office metadata, event handlers or arbitrary CSS to another application.
use std::{
    borrow::Cow,
    collections::{HashMap, HashSet},
};

pub const MAX_HTML: usize = 96 * 1024;
pub const MAX_TEXT: usize = 256 * 1024;

fn style(input: &str) -> Option<Cow<'_, str>> {
    let mut safe = Vec::new();
    for declaration in input.split(';').take(64) {
        let Some((key, value)) = declaration.split_once(':') else {
            continue;
        };
        let key = key.trim().to_ascii_lowercase();
        let value = value.trim().to_ascii_lowercase();
        match (key.as_str(), value.as_str()) {
            ("font-weight", "bold" | "600" | "700" | "800" | "900")
            | ("font-style", "italic")
            | ("text-decoration" | "text-decoration-line", "underline" | "line-through") => {}
            ("color", s)
                if matches!(s.len(), 4 | 7)
                    && s.starts_with('#')
                    && s[1..].bytes().all(|b| b.is_ascii_hexdigit()) => {}
            _ => continue,
        }
        safe.push(format!("{key}:{value}"));
    }
    (!safe.is_empty()).then(|| Cow::Owned(safe.join(";")))
}

pub fn clean(html: &str) -> Option<(String, String)> {
    if html.is_empty()
        || html.len() > MAX_HTML
        || html.contains('\0')
        || html.bytes().filter(|b| *b == b'<').count() > 2048
    {
        return None;
    }
    let allow = HashSet::from([
        "b",
        "strong",
        "i",
        "em",
        "u",
        "s",
        "del",
        "sup",
        "sub",
        "code",
        "pre",
        "br",
        "p",
        "div",
        "span",
        "blockquote",
        "ul",
        "ol",
        "li",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "table",
        "thead",
        "tbody",
        "tr",
        "td",
        "th",
    ]);
    let mut filter = ammonia::Builder::default();
    let result = filter
        .tags(allow)
        .tag_attributes(HashMap::new())
        .generic_attributes(HashSet::from(["style"]))
        .link_rel(None)
        .strip_comments(true)
        .add_clean_content_tags([
            "template", "iframe", "svg", "object", "noscript", "head", "title", "form", "math",
        ])
        .attribute_filter(|_, attr, v| if attr == "style" { style(v) } else { None })
        .clean(html)
        .to_string();
    if result.len() > MAX_HTML || result.is_empty() {
        return None;
    }

    // This is only the normalized, tag-limited output of the HTML parser.
    // Its attribute values cannot contain markup.
    let mut plain = String::new();
    let mut rest = result.as_str();
    while let Some((before, tag)) = rest.split_once('<') {
        plain.push_str(&html_escape::decode_html_entities(before));
        let (name, after) = tag.split_once('>')?;
        let name = name.split_ascii_whitespace().next()?;
        if name == "br"
            || matches!(
                name,
                "/p" | "/div"
                    | "/li"
                    | "/tr"
                    | "/pre"
                    | "/blockquote"
                    | "/h1"
                    | "/h2"
                    | "/h3"
                    | "/h4"
                    | "/h5"
                    | "/h6"
            ) && !plain.ends_with('\n')
        {
            plain.push('\n');
        } else if matches!(name, "/td" | "/th") {
            plain.push('\t');
        }
        rest = after;
    }
    plain.push_str(&html_escape::decode_html_entities(rest));
    if plain.trim().is_empty() || plain.len() > MAX_TEXT || plain.contains('\0') {
        return None;
    }
    Some((result, plain.trim_end_matches(['\n', '\t']).to_string()))
}

pub fn same(plain: &str, formatted: &str) -> bool {
    // Different producers insert whitespace around blocks and tables.
    plain
        .chars()
        .filter(|c| !c.is_whitespace())
        .eq(formatted.chars().filter(|c| !c.is_whitespace()))
}

pub fn valid_text(raw: &str) -> bool {
    !raw.is_empty() && raw.len() <= MAX_TEXT && !raw.contains('\0')
}

pub fn copy_multi(text: String, html: String) -> bool {
    use wl_clipboard_rs::copy::{MimeSource, MimeType, Options, Source};
    let content = vec![
        MimeSource {
            source: Source::Bytes(text.into_bytes().into_boxed_slice()),
            mime_type: MimeType::Text,
        },
        MimeSource {
            source: Source::Bytes(html.into_bytes().into_boxed_slice()),
            mime_type: MimeType::Specific("text/html".to_string()),
        },
    ];
    Options::new().copy_multi(content).is_ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn formatting_without_active_or_remote_content() {
        let raw = r#"<html><head><title>private</title></head><!-- private -->
            <body><p onclick='other'><a href='file:///etc/passwd'>你好 &amp; </a><b>世界</b></p>
            <div style="font-weight: 700; background:url('private');color:#AABBCC">附件</div>
            <img src='https://test.invalid/file'><script>private</script><style>private</style>
            <iframe>private</iframe><svg><title>private</title></svg></body></html>"#;
        let (html, text) = clean(raw).unwrap();
        assert!(html.contains("<b>世界</b>"));
        assert!(html.contains("font-weight:700;color:#aabbcc"));
        for v in [
            "private", "href", "src", "onclick", "url(", "script", "svg", "iframe",
        ] {
            assert!(!html.contains(v));
        }
        assert!(same("你好 & 世界\n附件", &text));
        assert!(!same("你好", &text));
        assert_eq!(clean(&html).unwrap().0, html);
    }

    #[test]
    fn plain_fallback_and_limits() {
        let (html, plain) = clean("<b>中文</b><br>1 &lt; 3 &#x1f680;").unwrap();
        assert_eq!(plain, "中文\n1 < 3 🚀");
        assert!(html.contains("&lt;"));
        for invalid in [
            "\0hello",
            "<img src='x'>",
            "<script>only</script>",
            &"<a>".repeat(3000),
            &"a".repeat(MAX_HTML + 1),
        ] {
            assert!(clean(invalid).is_none());
        }
    }
}

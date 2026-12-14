//! File-list filtering (DepotDownloader `-filelist` semantics):
//! literal paths (case-insensitive, separator-normalized) or `regex:` entries.

#[derive(Clone, Debug)]
pub enum FileFilter {
    None,
    Combined(Vec<FileFilterEntry>),
    Regex(regex::Regex),
}

#[derive(Clone, Debug)]
pub enum FileFilterEntry {
    Literal(String),
    Regex(regex::Regex),
}

impl FileFilter {
    pub fn from_filelist(lines: &[String]) -> Result<Self, regex::Error> {
        let mut entries = Vec::with_capacity(lines.len());
        for line in lines {
            if let Some(pattern) = line.strip_prefix("regex:") {
                if pattern.is_empty() {
                    return Err(regex::Error::Syntax(
                        "empty regex: pattern in filelist".to_owned(),
                    ));
                }
                let re = regex::RegexBuilder::new(pattern)
                    .case_insensitive(true)
                    .build()?;
                entries.push(FileFilterEntry::Regex(re));
            } else {
                entries.push(FileFilterEntry::Literal(line.clone()));
            }
        }
        Ok(Self::Combined(entries))
    }

    pub fn matches(&self, filename: &str) -> bool {
        match self {
            Self::None => true,
            Self::Combined(entries) => entries.iter().any(|entry| match entry {
                FileFilterEntry::Literal(lit) => {
                    let norm_file = filename.replace('\\', "/");
                    let norm_lit = lit.replace('\\', "/");
                    norm_file.eq_ignore_ascii_case(&norm_lit)
                }
                FileFilterEntry::Regex(re) => {
                    re.is_match(filename) || re.is_match(&filename.replace('\\', "/"))
                }
            }),
            Self::Regex(re) => re.is_match(filename),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn literal_and_regex_entries() {
        let f = FileFilter::from_filelist(&[
            "game/bin/server.dll".into(),
            "regex:^maps/.*\\.vpk$".into(),
        ])
        .unwrap();
        assert!(f.matches("game/bin/server.dll"));
        assert!(f.matches("maps/de_dust2.vpk"));
        assert!(!f.matches("game/bin/server.exe"));
        // Literal match is case-insensitive + separator-normalized.
        assert!(f.matches("GAME\\BIN\\SERVER.DLL"));
    }

    #[test]
    fn regex_matches_case_insensitively_like_legacy_ddm() {
        let f = FileFilter::from_filelist(&[
            "regex:^data/.*\\.txt$".into(),
            "bin/Game.exe".into(),
        ])
        .unwrap();
        assert!(f.matches("Data/Example.TXT"));
        assert!(f.matches("Data\\Sub\\Note.Txt"));
        assert!(f.matches("bin\\Game.exe"));
        assert!(!f.matches("Data/Example.bin"));

        // Explicit inline flag (?-i) overrides default case-insensitivity.
        let strict = FileFilter::from_filelist(&["regex:(?-i)^Data/Exact\\.TXT$".into()]).unwrap();
        assert!(strict.matches("Data/Exact.TXT"));
        assert!(!strict.matches("data/exact.txt"));

        // Invalid or empty regex patterns are rejected cleanly.
        assert!(FileFilter::from_filelist(&["regex:[unclosed".into()]).is_err());
        assert!(FileFilter::from_filelist(&["regex:".into()]).is_err());
    }
}

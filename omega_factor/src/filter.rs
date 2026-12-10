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
                entries.push(FileFilterEntry::Regex(regex::Regex::new(pattern)?));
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
}

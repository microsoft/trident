use std::ops::Range;

use uuid::Uuid;
use winnow::{stream::LocatingSlice, token::take_while, ModalResult, Parser};

enum SearchArg<'a> {
    FsUuid,
    Set(&'a str),
    Uuid,
    Other(&'a str),
}

struct SearchToken<'a> {
    arg: SearchArg<'a>,
    span: Range<usize>,
}

fn classify_search_arg(value: &str) -> SearchArg<'_> {
    match value {
        "-u" | "--fs-uuid" => SearchArg::FsUuid,
        "-s" => SearchArg::Set("root"),
        _ => {
            if let Some(variable) = value.strip_prefix("--set=") {
                SearchArg::Set(variable)
            } else if Uuid::parse_str(value).is_ok() {
                SearchArg::Uuid
            } else {
                SearchArg::Other(value)
            }
        }
    }
}

fn next_search_word<'a>(
    input: &mut LocatingSlice<&'a str>,
) -> ModalResult<(&'a str, Range<usize>)> {
    take_while(0.., char::is_whitespace).parse_next(input)?;
    take_while(1.., |c: char| !c.is_whitespace())
        .with_span()
        .parse_next(input)
}

fn tokenize_search(line: &str) -> Option<Vec<SearchToken<'_>>> {
    if line.chars().any(|c| {
        matches!(
            c,
            '\'' | '"' | '\\' | '$' | ';' | '#' | '`' | '|' | '&' | '(' | ')' | '{' | '}'
        )
    }) {
        return None;
    }

    let mut input = LocatingSlice::new(line.trim_end());
    let (command, _) = next_search_word(&mut input).ok()?;
    if command != "search" {
        return None;
    }

    let mut tokens = Vec::new();
    while !input.is_empty() {
        let (word, span) = next_search_word(&mut input).ok()?;
        tokens.push(SearchToken {
            arg: classify_search_arg(word),
            span,
        });
    }

    Some(tokens)
}

fn root_search_uuid_span(line: &str) -> Option<Range<usize>> {
    let tokens = tokenize_search(line)?;
    let mut searches_uuid = false;
    let mut destination = None;
    let mut uuid_span = None;

    for (index, token) in tokens.iter().enumerate() {
        match &token.arg {
            SearchArg::FsUuid => {
                if searches_uuid {
                    return None;
                }
                searches_uuid = true;
            }
            SearchArg::Set(variable) => {
                if destination.replace(*variable).is_some() {
                    return None;
                }
                if &line[token.span.clone()] == "-s" && index + 1 != tokens.len() {
                    return None;
                }
            }
            SearchArg::Uuid => {
                if uuid_span.replace(token.span.clone()).is_some() {
                    return None;
                }
            }
            SearchArg::Other("-f" | "--file" | "-l" | "--label" | "--set" | "--") => return None,
            SearchArg::Other(value) if value.starts_with("-s") => return None,
            SearchArg::Other(_) => {}
        }
    }

    if searches_uuid && destination == Some("root") {
        uuid_span
    } else {
        None
    }
}

/// Finds one unambiguous UUID in a simple root-search command, preserving source offsets.
pub(super) fn find_root_search_uuid(contents: &str) -> Option<Range<usize>> {
    let mut offset = 0;
    let mut selected = None;

    for line in contents.split_inclusive('\n') {
        if let Some(span) = root_search_uuid_span(line) {
            if selected.is_some() {
                return None;
            }
            selected = Some(offset + span.start..offset + span.end);
        }
        offset += line.len();
    }

    selected
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn finds_uuid_without_normalizing_other_arguments() {
        let uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa";
        for command in [
            format!("\tsearch\t--set=root --future-flag --fs-uuid {uuid} \r\n"),
            format!("search --hint-efi=hd0,gpt1 --fs-uuid {uuid} --set=root"),
            format!("search --future-option opaque -u {uuid} -s"),
        ] {
            let contents = format!("set title=\"unchanged\"\n{command}");
            let span = find_root_search_uuid(&contents).unwrap();
            assert_eq!(&contents[span], uuid);
        }
    }

    #[test]
    fn rejects_ambiguous_or_unsupported_searches() {
        let uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa";
        let other_uuid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb";
        for (index, command) in [
            format!("search --fs-uuid --set=root --device-id {other_uuid} {uuid}"),
            format!("search --fs-uuid --set=root {uuid}\nsearch -u {other_uuid} -s"),
            format!("search --fs-uuid --set=other {uuid}"),
            format!("search --fs-uuid --set=root --set=other {uuid}"),
            format!("search --fs-uuid --set=root -sother {uuid}"),
            format!("search --fs-uuid -s other {uuid}"),
            format!("search --fs-uuid --set=root --label {uuid}"),
            format!("search --fs-uuid --fs-uuid --set=root {uuid}"),
            format!("search --fs-uuid --set=root \"{uuid}\""),
            format!("search --fs-uuid --set=root {uuid}; configfile next.cfg"),
            format!("# search --fs-uuid --set=root {uuid}"),
            "search --fs-uuid --set=root $boot_uuid".to_owned(),
        ]
        .into_iter()
        .enumerate()
        {
            assert_eq!(find_root_search_uuid(&command), None, "case {index}");
        }
    }
}

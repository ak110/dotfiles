use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

#[test]
fn invalid_modes_report_usage_without_waiting_for_eof() {
    for args in [vec![], vec!["bad"]] {
        let mut child = Command::new(env!("CARGO_BIN_EXE_claude-statusline"))
            .args(args)
            .stdin(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let input = child.stdin.take().unwrap();
        let limit = Instant::now() + Duration::from_secs(30);
        while child.try_wait().unwrap().is_none() {
            if Instant::now() >= limit {
                drop(input);
                child.wait().unwrap();
                panic!("waiting for stdin");
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        let output = child.wait_with_output().unwrap();
        assert_eq!(output.status.code(), Some(1));
        assert_eq!(
            String::from_utf8(output.stderr).unwrap().trim(),
            "usage: claude-statusline <statusline|agy-statusline>"
        );
    }
}

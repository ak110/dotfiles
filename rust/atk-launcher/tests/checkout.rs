use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

fn install(name: &str) -> PathBuf {
    let root = Path::new(env!("CARGO_TARGET_TMPDIR")).join(name);
    if root.exists() {
        fs::remove_dir_all(&root).unwrap();
    }
    fs::create_dir_all(root.join("bin")).unwrap();
    let binary = Path::new(env!("CARGO_BIN_EXE_atk-launcher"));
    let entry = root
        .join("bin")
        .join(format!("atk{}", std::env::consts::EXE_SUFFIX));
    fs::copy(binary, entry).unwrap();
    root
}

fn run(root: &Path, configure: impl FnOnce(&mut Command)) -> Output {
    let entry = root
        .join("bin")
        .join(format!("atk{}", std::env::consts::EXE_SUFFIX));
    let mut command = Command::new(entry);
    command.args(["agents", "list"]).current_dir(root);
    configure(&mut command);
    command.output().unwrap()
}

#[test]
fn missing_launch_script_shows_path_of_running_os() {
    let root = install("missing-launch");
    let init = Command::new("git")
        .args(["init", "--quiet"])
        .current_dir(&root)
        .status();
    assert!(init.unwrap().success());
    let output = run(&root, |_| {});
    let errors = String::from_utf8(output.stderr).unwrap();
    assert_eq!(output.status.code(), Some(127), "{errors}");
    let path = if cfg!(windows) {
        r"agent-toolkit\scripts\launch.py"
    } else {
        "agent-toolkit/scripts/launch.py"
    };
    let (_, action) = errors.split_once("次の操作: ").unwrap();
    assert!(action.contains(path), "{errors}");
}

#[cfg(unix)]
#[test]
fn output_of_failed_git_is_not_used_as_checkout() {
    use std::os::unix::fs::PermissionsExt;

    let root = install("failed-git");
    let git = root.join("git");
    fs::write(&git, "#!/bin/sh\npwd\nexit 128\n").unwrap();
    fs::set_permissions(&git, fs::Permissions::from_mode(0o755)).unwrap();
    let output = run(&root, |command| {
        command.env("PATH", &root);
    });
    let errors = String::from_utf8(output.stderr).unwrap();
    assert_eq!(output.status.code(), Some(127), "{errors}");
    assert!(errors.contains("所属Git管理先を解決できません"), "{errors}");
}

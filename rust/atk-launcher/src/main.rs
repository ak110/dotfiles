use std::env;
use std::ffi::{OsStr, OsString};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{self, Command, Stdio};

use anyhow::{bail, Context, Result};

#[cfg(windows)]
mod windows_caller;

#[cfg(windows)]
const UV: &str = "uv.exe";
#[cfg(not(windows))]
const UV: &str = "uv";
const UV_FAILURE: &str = "uvの起動に失敗しました。PATHにあるuvを確認して再実行してください";

fn absolute_env(name: &str) -> Option<PathBuf> {
    env::var_os(name)
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
}

fn launch_cache() -> Result<PathBuf> {
    #[cfg(windows)]
    let base = absolute_env("LOCALAPPDATA")
        .or_else(|| absolute_env("USERPROFILE").map(|home| home.join("AppData").join("Local")))
        .context("LOCALAPPDATAまたはUSERPROFILEを確認して再実行してください")?;
    #[cfg(not(windows))]
    let base = absolute_env("XDG_CACHE_HOME")
        .or_else(|| absolute_env("HOME").map(|home| home.join(".cache")))
        .context("XDG_CACHE_HOMEまたはHOMEを確認して再実行してください")?;
    let base = base.join("agent-toolkit");
    #[cfg(windows)]
    let base = base.join("Cache");
    Ok(base.join("launch-uv-cache"))
}

fn launch_command(root: &Path, cache: &Path, args: &[OsString]) -> Result<(Command, bool)> {
    if !root.is_absolute() {
        bail!("配布ルートは絶対パスで指定してください: {}", root.display());
    }
    let (hook, args) = match args {
        [flag, tail @ ..] if flag == "--hook" => (true, tail),
        _ => (false, args),
    };
    if args.is_empty() {
        bail!("launch.pyに渡す起動引数を指定してください");
    }
    let mut command = Command::new(UV);
    command
        .args(["run", "--cache-dir"])
        .arg(cache)
        .args(["--no-config", "--no-project", "--python", "3.15", "python"])
        .arg(root.join("scripts").join("launch.py"))
        .args(args);
    if hook {
        command.current_dir(
            root.ancestors()
                .last()
                .context("ファイルシステムの起点を特定できません")?,
        );
    }
    Ok((command, hook))
}

#[cfg(unix)]
fn execute(mut command: Command, hook: bool) -> Result<i32> {
    use std::os::unix::process::CommandExt;
    if !hook {
        return Err(command.exec().into());
    }
    Ok(i32::from(!command.status()?.success()))
}

#[cfg(not(unix))]
fn execute(mut command: Command, hook: bool) -> Result<i32> {
    let status = command.status()?;
    Ok(if hook {
        i32::from(!status.success())
    } else {
        status.code().unwrap_or(1)
    })
}

fn git_paths(directory: &Path, queries: &[&str], errors: Stdio) -> Vec<PathBuf> {
    let output = Command::new("git")
        .env_remove("GIT_DIR")
        .env_remove("GIT_WORK_TREE")
        .env_remove("GIT_COMMON_DIR")
        .env_remove("GIT_IMPLICIT_WORK_TREE")
        .env_remove("GIT_OBJECT_DIRECTORY")
        .env_remove("GIT_CEILING_DIRECTORIES")
        .args(["rev-parse", "--path-format=absolute"])
        .args(queries)
        .current_dir(directory)
        .stdin(Stdio::null())
        .stderr(errors)
        .output();
    output
        .ok()
        .filter(|output| output.status.success())
        .map(|output| {
            String::from_utf8_lossy(&output.stdout)
                .lines()
                .map(|line| Path::new(line).components().collect())
                .collect()
        })
        .unwrap_or_default()
}

fn same_directory(left: &Path, right: &Path) -> bool {
    matches!((fs::canonicalize(left), fs::canonicalize(right)), (Ok(left), Ok(right)) if left == right)
}

/// `bin/atk`・`bin/atk.cmd`と同じ決まりで起動先を選ぶ。 pyfltr: allow-comment(連動先)
fn checkout_root(installed: &Path, cwd: &Path) -> Option<PathBuf> {
    let installed_paths = git_paths(installed, &["--git-common-dir"], Stdio::inherit());
    let [installed_common] = installed_paths.as_slice() else {
        return None;
    };
    // Git外のcwdは通常の呼び出しなので、gitの診断を表示しない。 pyfltr: allow-comment(判断の理由)
    let current = git_paths(cwd, &["--git-common-dir", "--show-toplevel"], Stdio::null());
    Some(match current.as_slice() {
        [common, worktree] if same_directory(common, installed_common) => worktree.clone(),
        _ => installed.to_path_buf(),
    })
}

fn run_atk(entry: &Path, args: impl Iterator<Item = OsString>) -> Result<i32> {
    let directory = entry.parent().context("atkの置き場所を特定できません")?;
    let above = directory
        .parent()
        .context("atkの置き場所を特定できません")?;
    let root = if directory.join("launch.py").is_file() {
        above.to_path_buf()
    } else if let Some(checkout) = checkout_root(above, &env::current_dir()?) {
        checkout.join("agent-toolkit")
    } else {
        eprintln!("atkの所属Git管理先を解決できません。Gitの導入とdotfilesの配置を確かめて再実行してください。");
        eprintln!("次の操作: git --versionでGitの導入を確認し、dotfilesの作業ツリーでgit statusを実行してからatkを再実行してください。");
        return Ok(127);
    };
    let launch = root.join("scripts").join("launch.py");
    if !launch.is_file() {
        eprintln!("atkの起動先がありません: {}", launch.display());
        eprintln!(
            "次の操作: 対象worktreeの{}を復元してから再実行する。",
            Path::new("agent-toolkit")
                .join("scripts")
                .join("launch.py")
                .display()
        );
        return Ok(127);
    }
    let mut options = vec![
        OsString::from("--prepare-if-missing"),
        root.join("agent_toolkit").join("atk.py").into_os_string(),
    ];
    options.extend(args);
    #[cfg_attr(not(windows), allow(unused_mut))]
    let (mut command, hook) = launch_command(&root, &launch_cache()?, &options)?;
    #[cfg(windows)]
    windows_caller::prepare(&mut command);
    execute(command, hook).context(UV_FAILURE)
}

fn run() -> Result<i32> {
    let mut args = env::args_os().skip(1);
    let entry = env::current_exe()?;
    if entry
        .file_stem()
        .is_some_and(|name| name.eq_ignore_ascii_case("atk"))
    {
        return run_atk(&entry, args);
    }
    let root = args
        .next()
        .context("使い方: atk-launcher <配布ルート> [--hook] <launch.pyの引数>...")?;
    if root == OsStr::new("--version") && args.len() == 0 {
        println!("atk-launcher {}", env!("CARGO_PKG_VERSION"));
        return Ok(0);
    }
    let root = if root == "." {
        env::current_dir()?
    } else if root == "--codex-root" {
        absolute_env("PLUGIN_ROOT").context("CodexのPLUGIN_ROOTを確認して再実行してください")?
    } else {
        PathBuf::from(root)
    };
    let options = args.collect::<Vec<_>>();
    let forwarded;
    let options = match options.as_slice() {
        [flag, path] if flag == "--argv-json" => {
            let bytes = fs::read(path).context("引数ファイルを読み取れません")?;
            forwarded = serde_json::from_slice::<Vec<String>>(&bytes)
                .context("引数ファイルは文字列のJSON配列で指定してください")?
                .into_iter()
                .map(OsString::from)
                .collect::<Vec<_>>();
            forwarded.as_slice()
        }
        args => args,
    };
    let (command, hook) = launch_command(&root, &launch_cache()?, options)?;
    execute(command, hook).context(UV_FAILURE)
}

fn main() {
    process::exit(match run() {
        Ok(code) => code,
        Err(error) => {
            eprintln!("atk-launcher: {error:#}");
            1
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keeps_arguments_without_shell_quoting() {
        let root = env::current_dir().unwrap().join("配布 root");
        let cache = root.with_file_name("ユーザー cache");
        let args = [
            "--hook",
            "agent_toolkit/hook.py",
            "",
            "空 白",
            "a\"b",
            "--%",
            "C:\\foo\\",
        ]
        .map(OsString::from);
        let (command, hook) = launch_command(&root, &cache, &args).unwrap();
        assert!(hook);
        assert_eq!(command.get_current_dir(), root.ancestors().last());
        let actual = command.get_args().collect::<Vec<_>>();
        assert_eq!(actual[2], cache);
        assert_eq!(actual[8], root.join("scripts").join("launch.py"));
        assert_eq!(actual[9..], args[1..]);
    }
}

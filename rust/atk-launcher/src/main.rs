use std::env;
use std::ffi::{OsStr, OsString};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{self, Command};

use anyhow::{bail, Context, Result};

#[cfg(windows)]
const UV: &str = "uv.exe";
#[cfg(not(windows))]
const UV: &str = "uv";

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
        bail!("配布rootは絶対パスで指定してください: {}", root.display());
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

fn run() -> Result<i32> {
    let mut args = env::args_os().skip(1);
    let root = args
        .next()
        .context("使い方: atk-launcher <配布root> [--hook] <launch.pyの引数>...")?;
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
    execute(command, hook)
        .context("uvの起動に失敗しました。PATHにあるuvを確認して再実行してください")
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

CONFIG_OPTIONS = frozenset({"-c", "--config", "--enable", "--disable", "-p", "--profile"})
CWD_OPTIONS = frozenset({"-C", "--cd"})
HELP_OPTIONS = frozenset({"--help", "-h", "--version", "-V"})
VALUE_OPTIONS = (
    CONFIG_OPTIONS
    | CWD_OPTIONS
    | {
        "--remote",
        "--remote-auth-token-env",
        "--env",
        "-i",
        "--image",
        "-m",
        "--model",
        "--local-provider",
        "-s",
        "--sandbox",
        "-a",
        "--ask-for-approval",
        "--add-dir",
        "--color",
        "--thread-source",
        "--cyber-access-program",
        "--output-schema",
        "-o",
        "--output-last-message",
    }
)
NONINTERACTIVE_COMMANDS = frozenset({"exec", "e", "review"})
MANAGEMENT_COMMANDS = frozenset(
    {
        "a",
        "agents",
        "app-server",
        "apply",
        "archive",
        "cloud",
        "completion",
        "debug",
        "delete",
        "doctor",
        "exec-server",
        "features",
        "help",
        "login",
        "logout",
        "mcp",
        "migrate-nfs-db",
        "migrate-rollouts",
        "plugin",
        "queue",
        "remote-control",
        "sandbox",
        "unarchive",
        "update",
    }
)

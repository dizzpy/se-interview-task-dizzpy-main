import shlex

# metacharacters that only mean anything to a shell, present in the input means the caller expected shell semantics
FORBIDDEN_CHARACTERS = (";", "|", "&", "$", "`", ">", "<")

# a newline would let a second command ride along behind the first, so it is rejected with the metacharacters
FORBIDDEN_WHITESPACE = ("\n", "\r")

# read-only commands only, chosen so nothing on this list can modify the container or reach the network
ALLOWED_COMMANDS = (
    "ls",
    "cat",
    "pwd",
    "whoami",
    "ps",
    "df",
    "free",
    "uname",
    "uptime",
    "echo",
    "env",
    "id",
    "hostname",
)

# long enough for any real invocation of the commands above, short enough that nothing unbounded reaches shlex
MAX_COMMAND_LENGTH = 512


# the reason is returned to the caller verbatim, a rejected command should say why rather than fail silently
class CommandRejected(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


# rejects on the raw string before any parsing, so a metacharacter is caught even if the quoting is malformed
def reject_shell_syntax(raw):
    for character in FORBIDDEN_CHARACTERS:
        if character in raw:
            raise CommandRejected(f"command contains the shell metacharacter {character!r}")

    for character in FORBIDDEN_WHITESPACE:
        if character in raw:
            raise CommandRejected("command contains a newline")


def parse(raw):
    try:
        return shlex.split(raw)
    except ValueError as exc:
        raise CommandRejected(f"command could not be parsed: {exc}") from exc


def check_allowlist(argv):
    if argv[0] not in ALLOWED_COMMANDS:
        raise CommandRejected(
            f"command {argv[0]!r} is not allowed, permitted commands are: "
            + ", ".join(ALLOWED_COMMANDS)
        )


# the single entry point, returns the argv list to hand to lxd or raises with a reason, never a partly-checked list
def validate(raw):
    if not isinstance(raw, str) or not raw.strip():
        raise CommandRejected("command is required")

    if len(raw) > MAX_COMMAND_LENGTH:
        raise CommandRejected(f"command must be at most {MAX_COMMAND_LENGTH} characters")

    reject_shell_syntax(raw)

    argv = parse(raw)
    if not argv:
        raise CommandRejected("command is required")

    check_allowlist(argv)
    return argv

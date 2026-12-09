"""Create a private local configuration once, preserving existing settings."""

from pathlib import Path
from secrets import token_hex

if __name__ == "__main__":
    template = Path(".env.example").read_text()
    with Path(".env").open("x", encoding="utf8") as output:
        for line in template.splitlines():
            if line.endswith("=generate"):
                line = line.removesuffix("generate") + token_hex(24)
            print(line, file=output)

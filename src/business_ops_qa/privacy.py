import re

_SENSITIVE = re.compile(
    r"(?is)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----"
    r"|(?i:\bBearer\s+)[a-zA-Z0-9._~+/=-]+"
    r"|(?i:\b(?:password|passwd|app[_-]?secret|access[_-]?token|access[_-]?key(?:[_-]?(?:id|secret))?"
    r"|api[_-]?key)\s*[:=]\s*)[^\s,;]+"
    r"|\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b"
    r"|(?<![0-9])1[3-9][0-9]{9}(?![0-9])"
)


class Redactor:
    def __init__(self, secrets: list[str]):
        self.secrets = sorted({value for value in secrets if value}, key=len, reverse=True)

    def clean(self, text: str, limit: int) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "[已隐藏]")
        return _SENSITIVE.sub("[已隐藏]", text).replace("\x00", "").strip()[:limit]

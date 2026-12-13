from __future__ import annotations

import ipaddress
import re
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from urllib.parse import urlsplit

from . import gitlab_api, paths
from .errors import RateLimitError
from .jsonio import load_json, save_json

PLATFORMS = [
    "N64", "Xbox Series X/S", "Xbox 360", "Xbox One", "Xbox", "PS4", "PS3", "PS2", "PS1", "PSP", "GameCube", "Wii",
    "Switch", "Dreamcast", "SNES", "NES", "Game Boy", "GBA", "DS", "Outros",
]

EXTERNAL_PREFIX = "ext/"
DEFAULT_TARGET = "Windows"
TARGETS = ["Windows", "Linux", "macOS", "Android", "Switch", "Portátil ARM64", "Navegador"]
MAX_TARGETS = 8
_WINDOWS_ALIASES = ("windows", "pc", "windows/linux")


def safe_external_url(value: object) -> str:
    """Aceita links HTTPS públicos em formato seguro para abertura no navegador."""
    if not isinstance(value, str) or not value or len(value) > 300:
        return ""
    if any(ord(char) <= 32 or ord(char) == 127 for char in value) or "\\" in value:
        return ""
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").rstrip(".").lower()
        port = parsed.port
    except ValueError:
        return ""
    if (parsed.scheme.lower() != "https" or not host or not parsed.netloc
            or parsed.username is not None or parsed.password is not None
            or port not in (None, 443) or "." not in host):
        return ""
    if host == "localhost" or host.endswith(
        (".localhost", ".local", ".internal", ".lan", ".home", ".test", ".example", ".invalid")
    ):
        return ""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and (not address.is_global or address.is_multicast):
        return ""
    return value


def split_targets(value: object) -> list[str]:
    """"Switch, Android" (ou uma lista) → ["Switch", "Android"], sem repetir e com a grafia padrão."""
    parts = [str(v) for v in value] if isinstance(value, (list, tuple)) else re.split(r"[,;]", str(value or ""))
    known = {t.lower(): t for t in TARGETS}
    out: list[str] = []
    for part in parts:
        name = " ".join(part.split())[:30]
        name = known.get(name.lower(), name)
        if name and name.lower() not in {o.lower() for o in out}:
            out.append(name)
    return out[:MAX_TARGETS]


def join_targets(value: object) -> str:
    """Forma gravada no catálogo: "A, B". Vazio quer dizer só Windows (o padrão)."""
    names = split_targets(value)
    if len(names) == 1 and names[0].lower() == DEFAULT_TARGET.lower():
        return ""
    return ", ".join(names)


def is_windows_target(name: str) -> bool:
    return name.strip().lower() in _WINDOWS_ALIASES

_PLATFORM_PATTERNS: list[tuple[str, str]] = [
    ("N64", r"\bn64\b|nintendo ?64"),
    ("Xbox 360", r"xbox ?360|\bx360\b|xenon"),
    ("Xbox Series X/S", r"xbox series [xs]|\bseries [xs]\b"),
    ("PS4", r"\bps4\b|playstation ?4"),
    ("PS3", r"\bps3\b|playstation ?3"),
    ("PSP", r"\bpsp\b|playstation portable"),
    ("Dreamcast", r"dreamcast|\bdc\b"),
    ("SNES", r"\bsnes\b|super nintendo|super famicom"),
    ("NES", r"\bnes\b|famicom"),
    ("PS2", r"\bps2\b|playstation ?2"),
    ("PS1", r"\bps1\b|\bpsx\b|playstation ?1|\bpsone\b"),
    ("GameCube", r"game ?cube|\bgcn\b"),
    ("Wii", r"\bwii\b"),
    ("Switch", r"nintendo switch|\bswitch\b"),
    ("GBA", r"\bgba\b|game ?boy advance"),
    ("Game Boy", r"game ?boy|\bgbc\b"),
    ("DS", r"\bnds\b|nintendo ds"),
    ("Xbox", r"\bxbox\b"),
]

_TOOL_RE = re.compile(
    r"(launcher|recompiler|toolkit|\btools?\b|library|framework|runtime|plugin|"
    r"mod ?manager|awesome|\blist\b|decomp(?:ilation)? (?:tool|project of)|template)",
    re.I,
)
_KNOWN_TOOLS = {"n64recomp", "xenonrecomp", "xenia", "rexglue", "ps3recomp", "n64modernruntime"}


@dataclass
class Entry:
    repo: str
    name: str = ""
    platform: str = "Outros"
    description: str = ""
    notes: str = ""
    source: str = "catalog"  # catalog | user | discovered
    asset_hint: str = ""
    stars: int = 0
    pushed_at: str = ""
    homepage: str = ""
    cover_title: str = ""  # nome do jogo original, usado para achar a capa
    cover: str = ""  # link ou arquivo local de uma capa própria
    target: str = ""  # para onde o jogo foi portado: uma ou mais, "Windows, Switch"; vazio = só Windows
    created_at: str = ""  # só nos descobertos (usado na avaliação de risco)
    adult: bool = False  # conteúdo adulto/sugestivo: escondido, a menos que o usuário ligue
    link: str = ""  # jogos fora do GitHub: página onde baixar (ex.: itch.io)
    added_at: str = ""  # quando entrou no catálogo (ISO), para o filtro de novidades

    def __post_init__(self) -> None:
        if not self.name:
            self.name = pretty_name(self.repo.split("/")[-1])
        self.target = join_targets(self.target)

    @property
    def targets(self) -> list[str]:
        """Todas as plataformas para onde o jogo foi portado (Windows quando nada foi definido)."""
        return split_targets(self.target) or [DEFAULT_TARGET]

    @property
    def runs_on_windows(self) -> bool:
        return any(is_windows_target(t) for t in self.targets)

    @property
    def key(self) -> str:
        return self.repo.lower()

    @property
    def owner(self) -> str:
        return self.repo.split("/")[0]

    @property
    def gitlab(self) -> bool:
        return gitlab_api.is_gitlab(self.repo)

    @property
    def external(self) -> bool:
        """Jogo que não está no GitHub: sem releases; o download é feito por você na página."""
        return self.repo.lower().startswith(EXTERNAL_PREFIX)

    @property
    def url(self) -> str:
        if self.external:
            return safe_external_url(self.link)
        if self.gitlab:
            return gitlab_api.web_url(self.repo)
        return f"https://github.com/{self.repo}"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Entry | None":
        if not isinstance(d, dict) or not parse_repo(str(d.get("repo", ""))):
            return None
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in names})


def external_repo(name: str, taken: set[str]) -> str:
    """Identificador interno (ext/nome) para um jogo fora do GitHub, sem repetir os existentes."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "jogo"
    repo, i = EXTERNAL_PREFIX + slug, 2
    while repo in taken:
        repo = f"{EXTERNAL_PREFIX}{slug}-{i}"
        i += 1
    return repo


def pretty_name(raw: str) -> str:
    s = raw.replace("_", " ").replace("-", " ")
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)
    s = re.sub(r"(?<=[A-Za-z])(?=\d)", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_repo(text: str) -> str | None:
    """Aceita owner/repo, URLs HTTPS oficiais e SSH do GitHub."""
    text = (text or "").strip()
    if not text:
        return None
    if text.lower().startswith(gitlab_api.PREFIX):
        return gitlab_api.parse(text)

    lowered = text.lower()
    if lowered.startswith("git@github.com:"):
        path = text[len("git@github.com:"):]
    elif "://" in text or lowered.startswith(("github.com/", "gitlab.com/")):
        candidate = text if "://" in text else "https://" + text
        try:
            parsed = urlsplit(candidate)
            host = (parsed.hostname or "").lower()
            if (parsed.scheme.lower() != "https" or parsed.username is not None
                    or parsed.password is not None or parsed.port is not None):
                return None
        except ValueError:
            return None
        if host == "gitlab.com":
            return gitlab_api.parse(candidate)
        if host != "github.com":
            return None
        path = parsed.path.lstrip("/")
    elif "github.com" in lowered or "gitlab.com" in lowered:
        # Não interpreta domínios citados em query strings ou caminhos como hosts confiáveis.
        return None
    else:
        path = text

    parts = [p for p in re.split(r"[/?#]", path) if p]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1]
    repo = re.sub(r"\.git$", "", repo)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", owner):
        return None
    if not re.fullmatch(r"[A-Za-z0-9._-]+", repo):
        return None
    return f"{owner}/{repo}"

def guess_platform(text: str) -> str:
    low = text.lower()
    for name, pattern in _PLATFORM_PATTERNS:
        if re.search(pattern, low):
            return name
    return "Outros"


def is_tool_repo(name: str, description: str = "") -> bool:
    if name.lower() in _KNOWN_TOOLS:
        return True
    return bool(_TOOL_RE.search(f"{name} {description}"))


_ADULT_RE = re.compile(
    r"(\bnsfw\b|\bhentai\b|\bporn\w*|\berotic\w*|\blewd\b|\becchi\b|\bsex(?:ual|y)?\b|\bnude\b|"
    r"\bnaked\b|\bxxx\b|\b18\+|\badult\b|\bwaifu\b|\bpeeping\b|\bstrip(?:per|tease)?\b|\bjiggle\b)",
    re.I,
)


def is_adult_repo(name: str, description: str = "", topics: list[str] | None = None) -> bool:
    text = " ".join([name.replace("-", " ").replace("_", " "), description, " ".join(topics or [])])
    return bool(_ADULT_RE.search(text))


# ----------------------------------------------------------------- fontes
def load_bundled() -> list[Entry]:
    data = load_json(paths.resource_path("data/catalog.json"), {})
    return _entries(data.get("games", []), "catalog")


def user_catalog_path() -> Path:
    return paths.data_dir() / "catalog.user.json"


def load_user() -> list[Entry]:
    data = load_json(user_catalog_path(), {})
    return _entries(data.get("games", []), "user")


def save_user(entries: list[Entry]) -> None:
    save_json(user_catalog_path(), {"version": 1, "games": [e.to_dict() for e in entries]})


def discovered_path() -> Path:
    return paths.data_dir() / "discovered.json"


def load_discovered() -> tuple[list[Entry], float]:
    data = load_json(discovered_path(), {})
    return _entries(data.get("items", []), "discovered"), float(data.get("ts", 0))


def save_discovered(entries: list[Entry]) -> None:
    save_json(discovered_path(), {"ts": time.time(), "items": [e.to_dict() for e in entries]})


def _entries(raw: list, source: str) -> list[Entry]:
    out = []
    for d in raw if isinstance(raw, list) else []:
        e = Entry.from_dict(d)
        if e:
            e.source = source
            out.append(e)
    return out


def merge(user: list[Entry], bundled: list[Entry], discovered: list[Entry],
          hidden: set[str] | None = None, show_adult: bool = True,
          keep: set[str] | None = None) -> list[Entry]:
    """Usuário sobrepõe o catálogo, que sobrepõe os descobertos. Sem duplicatas.

    Conteúdo adulto some do catálogo e dos descobertos quando show_adult é falso; o que o
    próprio usuário adicionou e o que está em `keep` (instalados) nunca é escondido."""
    hidden = hidden or set()
    keep = keep or set()
    out: dict[str, Entry] = {}
    for group in (user, bundled, discovered):
        for e in group:
            if e.key in out:
                continue
            if e.source != "user" and e.key in hidden:
                continue
            if e.adult and not show_adult and e.source != "user" and e.key not in keep:
                continue
            out[e.key] = e
    return list(out.values())


# -------------------------------------------------------------- descoberta
def discover(client, topics: list[str], min_stars: int = 10) -> tuple[list[Entry], Exception | None]:
    """Procura repositórios por tópico no GitHub. Retorna (entradas, erro_parcial)."""
    found: dict[str, Entry] = {}
    error: Exception | None = None
    for topic in topics:
        topic = topic.strip()
        if not topic:
            continue
        try:
            items = client.search_repos(topic, min_stars)
        except RateLimitError as e:
            error = e
            break
        except Exception as e:  # rede etc.: segue com o que já achou
            error = e
            break
        for it in items:
            full = it.get("full_name") or ""
            if not full or full.lower() in found:
                continue
            if it.get("archived") or it.get("fork"):
                continue
            name = it.get("name", "")
            desc = it.get("description") or ""
            if is_tool_repo(name, desc):
                continue
            text = " ".join([name, desc, " ".join(it.get("topics") or [])])
            found[full.lower()] = Entry(
                repo=full,
                name=pretty_name(name),
                platform=guess_platform(text),
                description=desc,
                source="discovered",
                stars=int(it.get("stargazers_count") or 0),
                pushed_at=it.get("pushed_at") or "",
                homepage=it.get("homepage") or "",
                created_at=it.get("created_at") or "",
                adult=is_adult_repo(name, desc, it.get("topics") or []),
            )
    return sorted(found.values(), key=lambda e: -e.stars), error

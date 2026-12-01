import asyncio
import logging
import math
import os
import random
import re
import shutil
import sys
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from lyrics import clean_song_title, fetch_lyrics
from storage import MusicStorage

# .env dosyasındaki ortam değişkenlerini yükle
load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("muzik_botu")

# YouTube çerez (cookies) desteği: VPN IP'lerinde "Sign in to confirm you're not a bot" hatasını aşar
def _get_ytdl_cookie_options() -> dict:
    cookie_file = os.getenv("YOUTUBE_COOKIES_FILE", "").strip()
    if not cookie_file and os.path.isfile("cookies.txt"):
        cookie_file = "cookies.txt"
    if cookie_file and os.path.isfile(cookie_file):
        logger.info("YouTube çerez dosyası kullanılıyor: %s", cookie_file)
        return {"cookiefile": cookie_file}

    browser = os.getenv("YOUTUBE_COOKIES_BROWSER", "").strip().lower()
    if browser:
        logger.info("YouTube çerezleri tarayıcıdan okunuyor: %s", browser)
        return {"cookiesfrombrowser": (browser,)}

    return {}


def _get_js_runtimes() -> dict:
    """YouTube JS doğrulaması için Deno (pip/container dahil) ve Node.js yollarını bulur."""
    runtimes: dict = {}

    deno_candidates = [
        shutil.which("deno"),
        str(Path.home() / ".local" / "bin" / "deno"),
        str(Path.home() / ".local" / "bin" / "deno.exe"),
        str(Path(sys.executable).parent / "deno"),
        str(Path(sys.executable).parent / "deno.exe"),
    ]
    try:
        import deno as _deno_pkg  # type: ignore

        finder = getattr(_deno_pkg, "find_deno_bin", None)
        if callable(finder):
            deno_candidates.insert(0, str(finder()))
    except Exception:
        pass

    for cand in deno_candidates:
        if cand and os.path.isfile(cand):
            runtimes["deno"] = {"path": cand}
            break

    node_path = shutil.which("node")
    if node_path:
        runtimes["node"] = {"path": str(node_path)}

    return runtimes or {"deno": {}, "node": {}}


_YTDL_COOKIE_OPTS = _get_ytdl_cookie_options()
_YTDL_JS_RUNTIMES = _get_js_runtimes()

# YouTube URL ve playlist bilgisi çekme seçenekleri
YTDL_URL_OPTIONS = {
    "format": "bestaudio[protocol^=m3u8]/bestaudio/best/234/233/18",
    "quiet": True,
    "no_warnings": True,
    "source_address": "0.0.0.0",
    "extract_flat": "in_playlist",
    "ignoreerrors": True,
    "js_runtimes": _YTDL_JS_RUNTIMES,
    "remote_components": ["ejs:github"],
    **_YTDL_COOKIE_OPTS,
}

# YouTube arama ve öneri sonuçlarını hızlıca listelemek için flat seçenekler
YTDL_FLAT_SEARCH_OPTIONS = {
    "quiet": True,
    "no_warnings": True,
    "source_address": "0.0.0.0",
    "extract_flat": True,
    "skip_download": True,
    "ignoreerrors": True,
    "js_runtimes": _YTDL_JS_RUNTIMES,
    **_YTDL_COOKIE_OPTS,
}

# Çalma anında gerçek ses akışı URL'sini çekmek için seçenekler
YTDL_STREAM_OPTIONS = {
    "format": "bestaudio[protocol^=m3u8]/bestaudio/best/234/233/18",
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "source_address": "0.0.0.0",
    "js_runtimes": _YTDL_JS_RUNTIMES,
    "remote_components": ["ejs:github"],
    **_YTDL_COOKIE_OPTS,
}

FFMPEG_RECONNECT_OPTS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"

IDLE_TIMEOUT_SECONDS = 300  # 5 dakika müzik çalmazsa ses kanalından ayrıl
SEARCH_RESULT_LIMIT = 10  # Arama başına gösterilecek sonuç sayısı
QUEUE_PAGE_SIZE = 10  # Sayfa başına gösterilecek sıra sayısı

LOOP_LABELS = {
    "off": "Kapalı",
    "track": "Tek Parça",
    "queue": "Tüm Sıra",
}

AUDIO_FILTERS: dict[str, tuple[str, Optional[str]]] = {
    "off": ("Normal (Kapalı)", None),
    "bassboost": ("Bass Boost", "bass=g=10:f=110:w=0.6"),
    "nightcore": ("Nightcore", "asetrate=48000*1.25,aresample=48000,atempo=1.0"),
    "slowed": ("Slowed + Reverb", "asetrate=48000*0.85,aresample=48000,aecho=0.8:0.88:60:0.4"),
    "8d": ("8D Audio", "apulsator=hz=0.125"),
    "karaoke": ("Karaoke (Vokal Azalt)", "stereotools=mlev=0.03"),
}

_YT_ID_REGEX = re.compile(r"(?:v=|youtu\.be/|/embed/|/shorts/)([A-Za-z0-9_-]{11})")


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"


def _is_url(text: str) -> bool:
    lowered = text.strip().lower()
    return lowered.startswith("http://") or lowered.startswith("https://")


def _extract_video_id(url: str) -> Optional[str]:
    match = _YT_ID_REGEX.search(url or "")
    return match.group(1) if match else None


def format_seconds(seconds: Optional[int]) -> str:
    if seconds is None or seconds < 0:
        return "Canlı / Bilinmiyor"
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def parse_timestamp(raw: str) -> Optional[int]:
    """'90', '1:30' veya '1:02:15' biçimindeki zamanı saniyeye çevirir."""
    raw = raw.strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    parts = raw.split(":")
    if not all(p.isdigit() for p in parts) or len(parts) > 3:
        return None
    total = 0
    for part in parts:
        total = total * 60 + int(part)
    return total


def build_progress_bar(elapsed: int, duration: Optional[int], length: int = 14) -> str:
    if not duration or duration <= 0:
        return "🔴 Canlı / Süre Bilinmiyor"
    clamped = max(0, min(elapsed, duration))
    ratio = clamped / duration
    pos = min(length - 1, int(ratio * length))
    bar = "▬" * pos + "🔘" + "▬" * (length - pos - 1)
    return f"`{bar}` `{format_seconds(clamped)} / {format_seconds(duration)}`"


@dataclass
class Track:
    title: str
    webpage_url: str
    requester_name: str
    requester_id: Optional[int] = None
    duration: Optional[int] = None
    thumbnail: Optional[str] = None
    uploader: Optional[str] = None
    stream_url: Optional[str] = None
    user_agent: Optional[str] = None
    video_id: Optional[str] = None

    @property
    def formatted_duration(self) -> str:
        return format_seconds(self.duration)

    def to_storage_dict(self) -> dict:
        return {
            "title": self.title,
            "url": self.webpage_url,
            "duration": self.duration,
            "uploader": self.uploader,
        }


class GuildMusicState:
    def __init__(self, bot: "MusicBot", guild: discord.Guild):
        self.bot = bot
        self.guild = guild
        self.queue: deque[Track] = deque()
        self.current: Optional[Track] = None
        self.volume: float = 1.0  # %100 varsayılan ses seviyesi
        self.loop_mode: str = "off"  # "off", "track", "queue"
        self.filter_name: str = "off"
        self.autoplay: bool = False
        self.history_ids: deque[str] = deque(maxlen=30)
        self.last_video_id: Optional[str] = None
        self.skip_votes: set[int] = set()
        self.text_channel: Optional[discord.abc.Messageable] = None
        self.idle_task: Optional[asyncio.Task] = None
        self.play_lock = asyncio.Lock()
        self.now_playing_message: Optional[discord.Message] = None
        self.now_playing_view: Optional["MusicControlView"] = None

        # İlerleme çubuğu ve /seek takibi
        self.started_at: Optional[float] = None
        self.paused_at: Optional[float] = None
        self.paused_total: float = 0.0
        self.seek_offset: int = 0
        self.play_generation: int = 0

    @property
    def elapsed_seconds(self) -> int:
        if self.started_at is None:
            return self.seek_offset
        now = self.paused_at if self.paused_at is not None else time.monotonic()
        elapsed = self.seek_offset + (now - self.started_at - self.paused_total)
        if self.current and self.current.duration:
            return max(0, min(int(elapsed), self.current.duration))
        return max(0, int(elapsed))

    def mark_playback_started(self, seek_offset: int = 0) -> None:
        self.seek_offset = max(0, seek_offset)
        self.started_at = time.monotonic()
        self.paused_at = None
        self.paused_total = 0.0

    def mark_paused(self) -> None:
        if self.paused_at is None:
            self.paused_at = time.monotonic()

    def mark_resumed(self) -> None:
        if self.paused_at is not None:
            self.paused_total += time.monotonic() - self.paused_at
            self.paused_at = None

    async def disable_now_playing_view(self) -> None:
        view = self.now_playing_view
        msg = self.now_playing_message
        self.now_playing_view = None
        self.now_playing_message = None
        if view:
            view.disable_all()
            view.stop()
        if msg and view:
            try:
                await msg.edit(view=view)
            except discord.HTTPException:
                pass

    def cancel_idle_timer(self) -> None:
        if self.idle_task and not self.idle_task.done():
            self.idle_task.cancel()
        self.idle_task = None

    def start_idle_timer(self) -> None:
        self.cancel_idle_timer()

        async def _disconnect_if_idle():
            try:
                await asyncio.sleep(IDLE_TIMEOUT_SECONDS)
                vc = self.guild.voice_client
                if vc and vc.is_connected() and not vc.is_playing() and not vc.is_paused():
                    self.queue.clear()
                    self.current = None
                    await self.disable_now_playing_view()
                    await vc.disconnect()
                    if self.text_channel:
                        await self.text_channel.send(
                            embed=discord.Embed(
                                description="⏱️ 5 dakikadır müzik çalmadığı için ses kanalından ayrıldım.",
                                color=discord.Color.orange(),
                            )
                        )
            except asyncio.CancelledError:
                pass

        self.idle_task = self.bot.loop.create_task(_disconnect_if_idle())


def build_now_playing_embed(state: GuildMusicState) -> discord.Embed:
    track = state.current
    vc = state.guild.voice_client
    is_paused = bool(vc and vc.is_paused())
    title = "⏸️ Duraklatıldı" if is_paused else "🎵 Şimdi Çalıyor"
    color = discord.Color.orange() if is_paused else discord.Color.blurple()

    if not track:
        return discord.Embed(title=title, description="Çalan parça yok.", color=color)

    progress = build_progress_bar(state.elapsed_seconds, track.duration)
    embed = discord.Embed(
        title=title,
        description=f"**[{track.title}]({track.webpage_url})**\n{progress}",
        color=color,
    )
    embed.add_field(name="İsteyen", value=track.requester_name, inline=True)
    embed.add_field(name="Ses", value=f"%{int(round(state.volume * 100))}", inline=True)
    embed.add_field(name="Döngü", value=LOOP_LABELS[state.loop_mode], inline=True)
    embed.add_field(name="Filtre", value=AUDIO_FILTERS[state.filter_name][0], inline=True)
    embed.add_field(name="Otomatik Öneri", value="Açık" if state.autoplay else "Kapalı", inline=True)
    embed.add_field(name="Sıradaki", value=f"{len(state.queue)} parça", inline=True)
    if track.thumbnail:
        embed.set_thumbnail(url=track.thumbnail)
    return embed


def build_queue_page_embed(state: GuildMusicState, page: int = 0) -> tuple[discord.Embed, int, int]:
    total_tracks = len(state.queue)
    total_pages = max(1, math.ceil(total_tracks / QUEUE_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))

    lines = []
    if state.current:
        lines.append(
            f"**Şimdi Çalıyor:** [{state.current.title}]({state.current.webpage_url}) "
            f"(`{format_seconds(state.elapsed_seconds)} / {state.current.formatted_duration}`)"
        )

    if total_tracks > 0:
        start = page * QUEUE_PAGE_SIZE
        end = start + QUEUE_PAGE_SIZE
        lines.append("\n**Sıradakiler:**")
        for idx, track in enumerate(list(state.queue)[start:end], start=start + 1):
            lines.append(
                f"`{idx}.` [{_truncate(track.title, 65)}]({track.webpage_url}) "
                f"(`{track.formatted_duration}`)"
            )

    embed = discord.Embed(
        title="🎶 Müzik Sırası",
        description="\n".join(lines) if lines else "📭 Müzik sırası şu an boş.",
        color=discord.Color.blurple(),
    )
    embed.set_footer(
        text=(
            f"Sayfa {page + 1}/{total_pages} • Toplam {total_tracks} parça | "
            f"Döngü: {LOOP_LABELS[state.loop_mode]} | Ses: %{int(round(state.volume * 100))}"
        )
    )
    return embed, page, total_pages


def _extract_url_tracks_sync(url: str, requester: discord.abc.User) -> list[Track]:
    """Doğrudan YouTube URL'sinden (tek video veya playlist) parça(ları) çıkarır."""
    with yt_dlp.YoutubeDL(YTDL_URL_OPTIONS) as ydl:
        info = ydl.extract_info(url, download=False)

    if not info:
        return []

    tracks: list[Track] = []
    if "entries" in info:
        entries = [e for e in info["entries"] if e]
        for entry in entries:
            video_url = entry.get("webpage_url") or entry.get("url")
            if not video_url:
                continue
            if not video_url.startswith("http"):
                video_url = f"https://www.youtube.com/watch?v={video_url}"

            tracks.append(
                Track(
                    title=entry.get("title") or "Bilinmeyen Parça",
                    webpage_url=video_url,
                    requester_name=requester.mention,
                    requester_id=requester.id,
                    duration=entry.get("duration"),
                    thumbnail=entry.get("thumbnail"),
                    uploader=entry.get("uploader") or entry.get("channel"),
                    video_id=entry.get("id") or _extract_video_id(video_url),
                )
            )
    else:
        video_url = info.get("webpage_url") or url
        tracks.append(
            Track(
                title=info.get("title") or "Bilinmeyen Parça",
                webpage_url=video_url,
                requester_name=requester.mention,
                requester_id=requester.id,
                duration=info.get("duration"),
                thumbnail=info.get("thumbnail"),
                uploader=info.get("uploader") or info.get("channel"),
                stream_url=info.get("url"),
                video_id=info.get("id") or _extract_video_id(video_url),
            )
        )

    return tracks


def _search_youtube_sync(
    query: str,
    requester: discord.abc.User,
    limit: int = SEARCH_RESULT_LIMIT,
) -> list[Track]:
    """YouTube'da arama yapar ve ilk `limit` (varsayılan 10) sonucu hızlıca döndürür."""
    with yt_dlp.YoutubeDL(YTDL_FLAT_SEARCH_OPTIONS) as ydl:
        info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)

    if not info or "entries" not in info:
        return []

    tracks: list[Track] = []
    for entry in info["entries"]:
        if not entry:
            continue
        video_url = entry.get("webpage_url") or entry.get("url")
        if not video_url:
            continue
        if not video_url.startswith("http"):
            video_url = f"https://www.youtube.com/watch?v={video_url}"

        thumbnails = entry.get("thumbnails") or []
        thumb = entry.get("thumbnail") or (thumbnails[-1].get("url") if thumbnails else None)

        tracks.append(
            Track(
                title=entry.get("title") or "Bilinmeyen Parça",
                webpage_url=video_url,
                requester_name=requester.mention,
                requester_id=requester.id,
                duration=entry.get("duration"),
                thumbnail=thumb,
                uploader=entry.get("uploader") or entry.get("channel"),
                video_id=entry.get("id") or _extract_video_id(video_url),
            )
        )

    return tracks[:limit]


def _fetch_autoplay_track_sync(seed_video_id: str, excluded_ids: set[str]) -> Optional[Track]:
    """YouTube Mix (RD) üzerinden daha önce çalınmamış benzer bir şarkı önerisi çeker."""
    mix_url = f"https://www.youtube.com/watch?v={seed_video_id}&list=RD{seed_video_id}"
    opts = dict(YTDL_FLAT_SEARCH_OPTIONS)
    opts["playlistend"] = 15

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(mix_url, download=False)
    except Exception:
        return None

    if not info or "entries" not in info:
        return None

    for entry in info["entries"]:
        if not entry:
            continue
        vid = entry.get("id") or _extract_video_id(entry.get("url") or "")
        if not vid or vid in excluded_ids:
            continue
        video_url = entry.get("webpage_url") or entry.get("url") or f"https://www.youtube.com/watch?v={vid}"
        if not video_url.startswith("http"):
            video_url = f"https://www.youtube.com/watch?v={vid}"
        thumbnails = entry.get("thumbnails") or []
        thumb = entry.get("thumbnail") or (thumbnails[-1].get("url") if thumbnails else None)

        return Track(
            title=entry.get("title") or "Önerilen Parça",
            webpage_url=video_url,
            requester_name="📻 Otomatik Öneri",
            requester_id=None,
            duration=entry.get("duration"),
            thumbnail=thumb,
            uploader=entry.get("uploader") or entry.get("channel"),
            video_id=vid,
        )
    return None


def _resolve_stream_sync(track: Track) -> Track:
    """Çalmadan hemen önce güncel ses akışı URL'sini alır; YouTube engellerse otomatik SoundCloud yedeğine geçer."""
    yt_attempts = [
        dict(YTDL_STREAM_OPTIONS),
        {
            **YTDL_STREAM_OPTIONS,
            "format": "bestaudio/best",
            "extractor_args": {"youtube": {"player_client": ["tv"]}},
        },
        {
            "format": "bestaudio/best",
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "source_address": "0.0.0.0",
            "js_runtimes": _YTDL_JS_RUNTIMES,
            "remote_components": ["ejs:github"],
            "extractor_args": {"youtube": {"player_client": ["android_vr"]}},
        },
    ]

    info = None
    last_error: Optional[Exception] = None
    for idx, opts in enumerate(yt_attempts, start=1):
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                candidate = ydl.extract_info(track.webpage_url, download=False)
            if candidate and candidate.get("url"):
                info = candidate
                break
        except Exception as exc:
            last_error = exc
            logger.warning("YouTube akış denemesi %d/%d başarısız (%s): %s", idx, len(yt_attempts), track.title, exc)

    # YouTube hosting IP'sini engellediyse (429 / PO Token / bot koruması), aynı şarkıyı SoundCloud'dan çek
    if not info and track.title:
        cleaned = clean_song_title(track.title)
        sc_queries = [cleaned]
        if track.title != cleaned:
            sc_queries.append(track.title)
        if track.uploader and "-" not in cleaned and track.uploader.lower() not in cleaned.lower():
            sc_queries.append(f"{track.uploader} {cleaned}")

        sc_opts = {
            "format": "bestaudio/best",
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "source_address": "0.0.0.0",
        }
        for sc_query in sc_queries:
            logger.info("YouTube akışı engellendi, SoundCloud yedeği deneniyor: %s", sc_query)
            try:
                with yt_dlp.YoutubeDL(sc_opts) as ydl:
                    sc_res = ydl.extract_info(f"scsearch1:{sc_query}", download=False)
                entries = [e for e in (sc_res.get("entries") or []) if e] if sc_res else []
                if entries and entries[0].get("url"):
                    info = entries[0]
                    logger.info("SoundCloud yedeği bulundu: %s", info.get("title"))
                    break
            except Exception as exc:
                logger.warning("SoundCloud yedeği başarısız (%s): %s", sc_query, exc)

    if not info or not info.get("url"):
        raise RuntimeError(f"Bu video için ses akışı alınamadı: {last_error}")

    track.stream_url = info["url"]
    headers = info.get("http_headers") or {}
    track.user_agent = headers.get("User-Agent")
    track.title = info.get("title") or track.title
    track.duration = info.get("duration") or track.duration
    track.thumbnail = info.get("thumbnail") or track.thumbnail
    track.uploader = info.get("uploader") or info.get("channel") or track.uploader
    track.video_id = track.video_id or _extract_video_id(track.webpage_url)
    return track


class QueuePaginationView(discord.ui.View):
    """Sayfalı müzik sırası görünümü (◀️ Önceki / Sonraki ▶️)."""

    def __init__(self, state: GuildMusicState, initial_page: int = 0):
        super().__init__(timeout=120)
        self.state = state
        self.page = initial_page
        self._update_buttons()

    def _update_buttons(self) -> None:
        total_pages = max(1, math.ceil(len(self.state.queue) / QUEUE_PAGE_SIZE))
        self.page = max(0, min(self.page, total_pages - 1))
        self.prev_btn.disabled = self.page <= 0
        self.next_btn.disabled = self.page >= total_pages - 1
        self.page_indicator.label = f"{self.page + 1} / {total_pages}"

    @discord.ui.button(emoji="◀️", label="Önceki", style=discord.ButtonStyle.secondary)
    async def prev_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.page -= 1
        embed, self.page, _ = build_queue_page_embed(self.state, self.page)
        self._update_buttons()
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="1 / 1", style=discord.ButtonStyle.secondary, disabled=True)
    async def page_indicator(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        pass

    @discord.ui.button(emoji="▶️", label="Sonraki", style=discord.ButtonStyle.secondary)
    async def next_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.page += 1
        embed, self.page, _ = build_queue_page_embed(self.state, self.page)
        self._update_buttons()
        await interaction.response.edit_message(embed=embed, view=self)


class FilterSelect(discord.ui.Select):
    def __init__(self, cog: "MusicCog", guild: discord.Guild, current_filter: str):
        self.cog = cog
        self.guild = guild
        options = [
            discord.SelectOption(
                label=label,
                value=key,
                default=(key == current_filter),
            )
            for key, (label, _) in AUDIO_FILTERS.items()
        ]
        super().__init__(placeholder="Ses efekti / filtre seç...", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        chosen = self.values[0]
        await interaction.response.defer(ephemeral=True)
        ok, message = await self.cog.apply_filter(self.guild, interaction.user, chosen)
        await interaction.followup.send(message, ephemeral=True)


class FilterSelectView(discord.ui.View):
    def __init__(self, cog: "MusicCog", guild: discord.Guild, current_filter: str):
        super().__init__(timeout=60)
        self.add_item(FilterSelect(cog, guild, current_filter))


class MusicControlView(discord.ui.View):
    """Şimdi Çalıyor mesajının altındaki etkileşimli kontrol butonları."""

    def __init__(self, cog: "MusicCog", guild: discord.Guild):
        super().__init__(timeout=None)
        self.cog = cog
        self.guild = guild
        self._sync_button_states()

    def _sync_button_states(self) -> None:
        state = self.cog.bot.get_state(self.guild)
        vc = self.guild.voice_client
        is_paused = bool(vc and vc.is_paused())

        if is_paused:
            self.pause_resume_btn.emoji = "▶️"
            self.pause_resume_btn.label = "Devam"
            self.pause_resume_btn.style = discord.ButtonStyle.success
        else:
            self.pause_resume_btn.emoji = "⏸️"
            self.pause_resume_btn.label = "Duraklat"
            self.pause_resume_btn.style = discord.ButtonStyle.primary

        loop_styles = {
            "off": ("🔁", "Döngü: Kapalı", discord.ButtonStyle.secondary),
            "track": ("🔂", "Döngü: Parça", discord.ButtonStyle.success),
            "queue": ("🔁", "Döngü: Sıra", discord.ButtonStyle.primary),
        }
        emoji, label, style = loop_styles[state.loop_mode]
        self.loop_btn.emoji = emoji
        self.loop_btn.label = label
        self.loop_btn.style = style

        if state.autoplay:
            self.autoplay_btn.label = "Oto: Açık"
            self.autoplay_btn.style = discord.ButtonStyle.success
        else:
            self.autoplay_btn.label = "Oto: Kapalı"
            self.autoplay_btn.style = discord.ButtonStyle.secondary

    def disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, (discord.ui.Button, discord.ui.Select)):
                child.disabled = True

    async def _check_same_voice(self, interaction: discord.Interaction) -> bool:
        vc = self.guild.voice_client
        user_voice = getattr(interaction.user, "voice", None)
        if not vc or not vc.is_connected():
            await interaction.response.send_message(
                "❌ Bot şu an bir ses kanalında değil.", ephemeral=True
            )
            return False
        if not user_voice or user_voice.channel != vc.channel:
            await interaction.response.send_message(
                "❌ Kontrolleri kullanmak için botla aynı ses kanalında olmalısın.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(emoji="⏸️", label="Duraklat", style=discord.ButtonStyle.primary, row=0)
    async def pause_resume_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_same_voice(interaction):
            return
        state = self.cog.bot.get_state(self.guild)
        if not self.cog.has_dj_permission(interaction.user, state):
            await interaction.response.send_message(
                "❌ Bu işlem için DJ rolü veya şarkıyı isteyen kişi olmalısın.", ephemeral=True
            )
            return
        vc = self.guild.voice_client
        if vc.is_playing():
            vc.pause()
            state.mark_paused()
        elif vc.is_paused():
            vc.resume()
            state.mark_resumed()
        else:
            await interaction.response.send_message("❌ Çalan bir şarkı yok.", ephemeral=True)
            return

        self._sync_button_states()
        await interaction.response.edit_message(
            embed=build_now_playing_embed(state), view=self
        )

    @discord.ui.button(emoji="⏭️", label="Geç", style=discord.ButtonStyle.secondary, row=0)
    async def skip_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_same_voice(interaction):
            return
        message = self.cog.handle_skip_request(self.guild, interaction.user)
        await interaction.response.send_message(message, ephemeral=True)

    @discord.ui.button(emoji="⏹️", label="Durdur", style=discord.ButtonStyle.danger, row=0)
    async def stop_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_same_voice(interaction):
            return
        state = self.cog.bot.get_state(self.guild)
        if not self.cog.has_dj_permission(interaction.user, state):
            await interaction.response.send_message(
                "❌ Müziği tamamen durdurmak için DJ rolüne sahip olmalısın.", ephemeral=True
            )
            return

        vc = self.guild.voice_client
        state.queue.clear()
        state.current = None
        state.loop_mode = "off"
        state.skip_votes.clear()
        state.cancel_idle_timer()
        self.disable_all()
        self.stop()
        state.now_playing_view = None
        state.now_playing_message = None

        await interaction.response.edit_message(
            embed=discord.Embed(
                description="⏹️ Müzik durduruldu ve ses kanalından ayrıldım.",
                color=discord.Color.red(),
            ),
            view=self,
        )
        if vc.is_playing() or vc.is_paused():
            vc.stop()
        await vc.disconnect()

    @discord.ui.button(emoji="🔁", label="Döngü: Kapalı", style=discord.ButtonStyle.secondary, row=0)
    async def loop_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_same_voice(interaction):
            return
        state = self.cog.bot.get_state(self.guild)
        if not self.cog.has_dj_permission(interaction.user, state):
            await interaction.response.send_message(
                "❌ Döngü modunu değiştirmek için DJ rolüne sahip olmalısın.", ephemeral=True
            )
            return
        order = ["off", "track", "queue"]
        state.loop_mode = order[(order.index(state.loop_mode) + 1) % len(order)]
        self._sync_button_states()
        await interaction.response.edit_message(
            embed=build_now_playing_embed(state), view=self
        )

    @discord.ui.button(emoji="📻", label="Oto: Kapalı", style=discord.ButtonStyle.secondary, row=0)
    async def autoplay_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_same_voice(interaction):
            return
        state = self.cog.bot.get_state(self.guild)
        state.autoplay = not state.autoplay
        self._sync_button_states()
        await interaction.response.edit_message(
            embed=build_now_playing_embed(state), view=self
        )

    @discord.ui.button(emoji="🔉", label="-%10", style=discord.ButtonStyle.secondary, row=1)
    async def vol_down_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_same_voice(interaction):
            return
        state = self.cog.bot.get_state(self.guild)
        new_pct = max(10, int(round(state.volume * 100)) - 10)
        state.volume = new_pct / 100.0
        vc = self.guild.voice_client
        if vc and vc.source and isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = state.volume
        await interaction.response.edit_message(
            embed=build_now_playing_embed(state), view=self
        )

    @discord.ui.button(emoji="🔊", label="+%10", style=discord.ButtonStyle.secondary, row=1)
    async def vol_up_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_same_voice(interaction):
            return
        state = self.cog.bot.get_state(self.guild)
        new_pct = min(100, int(round(state.volume * 100)) + 10)
        state.volume = new_pct / 100.0
        vc = self.guild.voice_client
        if vc and vc.source and isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = state.volume
        await interaction.response.edit_message(
            embed=build_now_playing_embed(state), view=self
        )

    @discord.ui.button(emoji="🔀", label="Karıştır", style=discord.ButtonStyle.secondary, row=1)
    async def shuffle_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_same_voice(interaction):
            return
        state = self.cog.bot.get_state(self.guild)
        if not self.cog.has_dj_permission(interaction.user, state):
            await interaction.response.send_message(
                "❌ Sırayı karıştırmak için DJ rolüne sahip olmalısın.", ephemeral=True
            )
            return
        if len(state.queue) < 2:
            await interaction.response.send_message(
                "❌ Karıştırmak için sırada en az 2 şarkı olmalı.", ephemeral=True
            )
            return
        items = list(state.queue)
        random.shuffle(items)
        state.queue = deque(items)
        await interaction.response.send_message("🔀 Müzik sırası karıştırıldı.", ephemeral=True)

    @discord.ui.button(emoji="📜", label="Sıra", style=discord.ButtonStyle.secondary, row=1)
    async def queue_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        state = self.cog.bot.get_state(self.guild)
        embed, page, _ = build_queue_page_embed(state, 0)
        view = QueuePaginationView(state, page)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @discord.ui.button(emoji="❤️", label="Favori", style=discord.ButtonStyle.secondary, row=2)
    async def favorite_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        state = self.cog.bot.get_state(self.guild)
        if not state.current:
            await interaction.response.send_message("❌ Şu an çalan bir şarkı yok.", ephemeral=True)
            return
        track = state.current
        added = self.cog.bot.storage.add_favorite(
            interaction.user.id,
            track.title,
            track.webpage_url,
            track.duration,
            track.uploader,
        )
        if added:
            await interaction.response.send_message(
                f"❤️ **{track.title}** favorilerine eklendi!", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                f"ℹ️ **{track.title}** zaten favorilerinde kayıtlı.", ephemeral=True
            )

    @discord.ui.button(emoji="📝", label="Sözler", style=discord.ButtonStyle.secondary, row=2)
    async def lyrics_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        state = self.cog.bot.get_state(self.guild)
        if not state.current:
            await interaction.response.send_message("❌ Şu an çalan bir şarkı yok.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        result = await fetch_lyrics(state.current.title)
        if not result:
            await interaction.followup.send(
                f"❌ **{state.current.title}** için şarkı sözü bulunamadı.", ephemeral=True
            )
            return
        header = result["track_name"]
        if result["artist_name"]:
            header = f"{result['artist_name']} - {header}"
        embed = discord.Embed(
            title=f"📝 {header}",
            description=_truncate(result["lyrics"], 3900),
            color=discord.Color.teal(),
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @discord.ui.button(emoji="🎛️", label="Filtre", style=discord.ButtonStyle.secondary, row=2)
    async def filter_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await self._check_same_voice(interaction):
            return
        state = self.cog.bot.get_state(self.guild)
        view = FilterSelectView(self.cog, self.guild, state.filter_name)
        await interaction.response.send_message(
            "🎛️ Uygulamak istediğin ses efektini seç:", view=view, ephemeral=True
        )


class SearchSelect(discord.ui.Select):
    def __init__(self, tracks: list[Track]):
        self.tracks = tracks
        options = []
        for idx, track in enumerate(tracks, start=1):
            label = _truncate(f"{idx}. {track.title}", 100)
            desc_parts = [f"Süre: {track.formatted_duration}"]
            if track.uploader:
                desc_parts.append(track.uploader)
            description = _truncate(" • ".join(desc_parts), 100)
            options.append(
                discord.SelectOption(
                    label=label,
                    description=description,
                    value=str(idx - 1),
                )
            )

        super().__init__(
            placeholder="Çalmak istediğin şarkıyı seç (1-10)...",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view: SearchSelectView = self.view  # type: ignore[assignment]
        selected_track = self.tracks[int(self.values[0])]
        view.disable_all()
        view.stop()

        embed = discord.Embed(
            title="✅ Şarkı Seçildi",
            description=f"**[{selected_track.title}]({selected_track.webpage_url})**",
            color=discord.Color.green(),
        )
        embed.add_field(name="Süre", value=selected_track.formatted_duration, inline=True)
        if selected_track.uploader:
            embed.add_field(name="Kanal", value=selected_track.uploader, inline=True)
        if selected_track.thumbnail:
            embed.set_thumbnail(url=selected_track.thumbnail)

        await interaction.response.edit_message(embed=embed, view=view)
        await view.cog.enqueue_track_from_interaction(interaction, selected_track)


class SearchSelectView(discord.ui.View):
    """YouTube arama sonuçları için 10 seçenekli seçim menüsü ve iptal butonu."""

    def __init__(
        self,
        cog: "MusicCog",
        requester: discord.abc.User,
        tracks: list[Track],
    ):
        super().__init__(timeout=60)
        self.cog = cog
        self.requester = requester
        self.message: Optional[discord.Message] = None
        self.add_item(SearchSelect(tracks))

    def disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, (discord.ui.Button, discord.ui.Select)):
                child.disabled = True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester.id:
            await interaction.response.send_message(
                "❌ Bu arama menüsünü yalnızca aramayı başlatan kişi kullanabilir.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(emoji="❌", label="İptal", style=discord.ButtonStyle.danger, row=1)
    async def cancel_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.disable_all()
        self.stop()
        await interaction.response.edit_message(
            embed=discord.Embed(
                description="❌ Arama iptal edildi.",
                color=discord.Color.light_grey(),
            ),
            view=self,
        )

    async def on_timeout(self) -> None:
        self.disable_all()
        if self.message:
            try:
                await self.message.edit(
                    embed=discord.Embed(
                        description="⏱️ Seçim süresi doldu (60 sn). Tekrar `/play` ile arayabilirsin.",
                        color=discord.Color.orange(),
                    ),
                    view=self,
                )
            except discord.HTTPException:
                pass


class MusicBot(commands.Bot):
    def __init__(self, command_prefix: str):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.voice_states = True

        super().__init__(
            command_prefix=command_prefix,
            intents=intents,
            help_command=None,
        )
        self.music_states: dict[int, GuildMusicState] = {}
        self.storage = MusicStorage()
        self._guild_synced = False

    def get_state(self, guild: discord.Guild) -> GuildMusicState:
        if guild.id not in self.music_states:
            self.music_states[guild.id] = GuildMusicState(self, guild)
        return self.music_states[guild.id]

    async def setup_hook(self) -> None:
        await self.add_cog(MusicCog(self))

    async def on_ready(self) -> None:
        logger.info("Bot giriş yaptı: %s (ID: %s)", self.user, self.user.id if self.user else "?")
        if not self._guild_synced:
            self._guild_synced = True
            for guild in self.guilds:
                try:
                    self.tree.copy_global_to(guild=guild)
                    synced = await self.tree.sync(guild=guild)
                    logger.info(
                        "'%s' sunucusuna %d slash komutu anında senkronize edildi.",
                        guild.name,
                        len(synced),
                    )
                except Exception as exc:
                    logger.error("'%s' sunucusuna slash komutları senkronize edilemedi: %s", guild.name, exc)
            # Çift komut görünmemesi için eski global komutları temizle
            try:
                self.tree.clear_commands(guild=None)
                await self.tree.sync()
            except Exception as exc:
                logger.warning("Global komut temizleme uyarısı: %s", exc)
        await self.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.listening,
                name="/play | YouTube Müzik",
            )
        )

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.CommandNotFound):
            return
        if isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(f"❌ Eksik parametre: `{error.param.name}`. Yardım için `/yardim` yazabilirsin.")
            return
        if isinstance(error, commands.BadArgument):
            await ctx.send("❌ Geçersiz parametre girdin. Lütfen sayı veya doğru biçim kullan.")
            return
        original = getattr(error, "original", error)
        logger.exception("Komut çalıştırılırken hata oluştu (%s): %s", ctx.command, original)
        try:
            await ctx.send(f"❌ Komut çalıştırılırken bir hata oluştu: `{original}`")
        except discord.HTTPException:
            pass


class MusicCog(commands.Cog):
    def __init__(self, bot: MusicBot):
        self.bot = bot

    def has_dj_permission(self, user: discord.abc.User, state: GuildMusicState) -> bool:
        """Sunucuda DJ rolü ayarlıysa kullanıcının tam kontrol yetkisini kontrol eder."""
        dj_role_id = self.bot.storage.get_dj_role(state.guild.id)
        if not dj_role_id:
            return True

        if not isinstance(user, discord.Member):
            return False

        perms = user.guild_permissions
        if perms.administrator or perms.manage_guild:
            return True

        if any(role.id == dj_role_id for role in user.roles):
            return True

        if state.current and state.current.requester_id == user.id:
            return True

        # Kanalda bottan başka sadece bu kişi varsa tam yetkili say
        vc = state.guild.voice_client
        if vc and vc.channel:
            listeners = [m for m in vc.channel.members if not m.bot]
            if len(listeners) == 1 and listeners[0].id == user.id:
                return True

        return False

    def handle_skip_request(self, guild: discord.Guild, user: discord.abc.User) -> str:
        """DJ yetkisi varsa anında geçer; yoksa oylamalı geçme (voteskip) uygular."""
        vc = guild.voice_client
        if not vc or (not vc.is_playing() and not vc.is_paused()):
            return "❌ Geçilecek bir şarkı yok."

        state = self.bot.get_state(guild)
        if self.has_dj_permission(user, state):
            if state.loop_mode == "track":
                state.current = None
            state.skip_votes.clear()
            vc.stop()
            return "⏭️ Şarkı geçildi."

        listeners = [m for m in vc.channel.members if not m.bot] if vc.channel else []
        required = max(1, math.ceil(len(listeners) / 2))

        if user.id in state.skip_votes:
            return f"🗳️ Zaten geçme oyu verdin. ({len(state.skip_votes)}/{required})"

        state.skip_votes.add(user.id)
        if len(state.skip_votes) >= required:
            if state.loop_mode == "track":
                state.current = None
            state.skip_votes.clear()
            vc.stop()
            return f"⏭️ Oylama tamamlandı ({required}/{required}), şarkı geçildi!"

        return f"🗳️ Geçme oyu eklendi: **{len(state.skip_votes)}/{required}**"

    async def _ensure_voice(self, ctx: commands.Context) -> Optional[discord.VoiceClient]:
        if not ctx.guild:
            await ctx.send("Bu komut yalnızca sunucularda kullanılabilir.")
            return None

        author_voice = getattr(ctx.author, "voice", None)
        if not author_voice or not author_voice.channel:
            await ctx.send("❌ Önce bir ses kanalına katılmalısın!")
            return None

        vc = ctx.guild.voice_client
        if vc is None:
            try:
                vc = await author_voice.channel.connect(timeout=20.0, reconnect=True)
            except Exception as exc:
                await ctx.send(f"❌ Ses kanalına bağlanılamadı: `{exc}`")
                return None
        elif vc.channel != author_voice.channel:
            await vc.move_to(author_voice.channel)

        return vc

    async def _refresh_now_playing_card(self, state: GuildMusicState) -> None:
        if state.now_playing_message and state.now_playing_view:
            state.now_playing_view._sync_button_states()
            try:
                await state.now_playing_message.edit(
                    embed=build_now_playing_embed(state),
                    view=state.now_playing_view,
                )
            except discord.HTTPException:
                pass

    def _build_ffmpeg_source(
        self,
        stream_url: str,
        volume: float,
        filter_name: str,
        seek_seconds: int = 0,
        user_agent: Optional[str] = None,
    ) -> discord.PCMVolumeTransformer:
        before_opts = FFMPEG_RECONNECT_OPTS
        if user_agent:
            safe_ua = user_agent.replace('"', "")
            before_opts = f'{before_opts} -user_agent "{safe_ua}"'
        if seek_seconds > 0:
            before_opts = f"{before_opts} -ss {seek_seconds}"

        options = "-vn"
        _, af = AUDIO_FILTERS.get(filter_name, ("Normal", None))
        if af:
            options = f'-vn -af "{af}"'

        audio_source = discord.FFmpegPCMAudio(
            stream_url,
            before_options=before_opts,
            options=options,
        )
        return discord.PCMVolumeTransformer(audio_source, volume=volume)

    async def _restart_current_at(self, guild: discord.Guild, seek_seconds: int) -> bool:
        """Çalan şarkıyı yeni saniye veya yeni ses filtresiyle kesintisiz yeniden başlatır."""
        state = self.bot.get_state(guild)
        async with state.play_lock:
            vc = guild.voice_client
            if not vc or not vc.is_connected() or not state.current:
                return False

            track = state.current
            if not track.stream_url:
                track = await asyncio.to_thread(_resolve_stream_sync, track)

            volume_source = self._build_ffmpeg_source(
                track.stream_url,
                state.volume,
                state.filter_name,
                seek_seconds=seek_seconds,
                user_agent=track.user_agent,
            )

            # Eski after_playback callback'inin sıradaki şarkıya geçmesini engelle
            state.play_generation += 1
            my_gen = state.play_generation

            if vc.is_playing() or vc.is_paused():
                vc.stop()
                for _ in range(50):
                    if not vc.is_playing() and not vc.is_paused():
                        break
                    await asyncio.sleep(0.02)

            def after_playback(error: Optional[Exception]) -> None:
                if state.play_generation != my_gen:
                    return
                if error:
                    logger.error("Ses oynatma hatası: %s", error)
                if state.current:
                    if state.loop_mode == "track":
                        state.queue.appendleft(state.current)
                    elif state.loop_mode == "queue":
                        state.queue.append(state.current)
                asyncio.run_coroutine_threadsafe(self._play_next(guild), self.bot.loop)

            state.mark_playback_started(seek_offset=seek_seconds)
            vc.play(volume_source, after=after_playback)
            await self._refresh_now_playing_card(state)
            return True

    async def apply_filter(
        self, guild: discord.Guild, user: discord.abc.User, filter_name: str
    ) -> tuple[bool, str]:
        state = self.bot.get_state(guild)
        if not self.has_dj_permission(user, state):
            return False, "❌ Ses filtresi değiştirmek için DJ rolüne sahip olmalısın."

        filter_name = filter_name.lower()
        if filter_name not in AUDIO_FILTERS:
            return False, f"❌ Geçersiz filtre. Seçenekler: {', '.join(AUDIO_FILTERS.keys())}"

        state.filter_name = filter_name
        label = AUDIO_FILTERS[filter_name][0]
        vc = guild.voice_client
        if vc and (vc.is_playing() or vc.is_paused()) and state.current:
            pos = state.elapsed_seconds
            await self._restart_current_at(guild, pos)
            return True, f"🎛️ Ses filtresi **{label}** olarak uygulandı."
        return True, f"🎛️ Ses filtresi **{label}** olarak ayarlandı (sıradaki şarkıda aktif olacak)."

    async def enqueue_track_from_interaction(
        self, interaction: discord.Interaction, track: Track
    ) -> None:
        guild = interaction.guild
        if not guild:
            return

        user_voice = getattr(interaction.user, "voice", None)
        if not user_voice or not user_voice.channel:
            await interaction.followup.send(
                "❌ Şarkıyı başlatmak için bir ses kanalında olmalısın!", ephemeral=True
            )
            return

        vc = guild.voice_client
        if vc is None:
            try:
                vc = await user_voice.channel.connect(timeout=20.0, reconnect=True)
            except Exception as exc:
                await interaction.followup.send(f"❌ Ses kanalına bağlanılamadı: `{exc}`")
                return
        elif vc.channel != user_voice.channel:
            await vc.move_to(user_voice.channel)

        state = self.bot.get_state(guild)
        if isinstance(interaction.channel, discord.abc.Messageable):
            state.text_channel = interaction.channel

        state.queue.append(track)

        if vc.is_playing() or vc.is_paused():
            embed = discord.Embed(
                title="➕ Sıraya Eklendi",
                description=f"**[{track.title}]({track.webpage_url})**",
                color=discord.Color.green(),
            )
            embed.add_field(name="Süre", value=track.formatted_duration, inline=True)
            embed.add_field(name="Sıra", value=f"#{len(state.queue)}", inline=True)
            if track.thumbnail:
                embed.set_thumbnail(url=track.thumbnail)
            await interaction.followup.send(embed=embed)
            await self._refresh_now_playing_card(state)
        else:
            await self._play_next(guild)

    async def _play_next(self, guild: discord.Guild) -> None:
        state = self.bot.get_state(guild)

        async with state.play_lock:
            vc = guild.voice_client
            if not vc or not vc.is_connected():
                state.current = None
                await state.disable_now_playing_view()
                return

            if vc.is_playing() or vc.is_paused():
                return

            if not state.queue:
                # Otomatik Öneri (Autoplay) açıksa benzer bir şarkı getir
                if state.autoplay and state.last_video_id:
                    excluded = set(state.history_ids)
                    excluded.add(state.last_video_id)
                    suggested = await asyncio.to_thread(
                        _fetch_autoplay_track_sync, state.last_video_id, excluded
                    )
                    if suggested:
                        state.queue.append(suggested)

            if not state.queue:
                state.current = None
                state.skip_votes.clear()
                await state.disable_now_playing_view()
                state.start_idle_timer()
                return

            state.cancel_idle_timer()
            state.skip_votes.clear()
            next_track = state.queue.popleft()
            state.current = next_track

            try:
                resolved_track = await asyncio.to_thread(_resolve_stream_sync, next_track)
                volume_source = self._build_ffmpeg_source(
                    resolved_track.stream_url,
                    state.volume,
                    state.filter_name,
                    seek_seconds=0,
                    user_agent=resolved_track.user_agent,
                )
            except Exception as exc:
                logger.exception("Parça oynatılırken hata oluştu: %s", next_track.title)
                if state.text_channel:
                    await state.text_channel.send(
                        embed=discord.Embed(
                            description=f"⚠️ **{next_track.title}** oynatılamadı, sıradakine geçiliyor.\n`{exc}`",
                            color=discord.Color.red(),
                        )
                    )
                state.current = None
                self.bot.loop.create_task(self._play_next(guild))
                return

            if resolved_track.video_id:
                state.last_video_id = resolved_track.video_id
                state.history_ids.append(resolved_track.video_id)

            state.play_generation += 1
            my_gen = state.play_generation

            def after_playback(error: Optional[Exception]) -> None:
                if state.play_generation != my_gen:
                    return
                if error:
                    logger.error("Ses oynatma hatası: %s", error)
                if state.current:
                    if state.loop_mode == "track":
                        state.queue.appendleft(state.current)
                    elif state.loop_mode == "queue":
                        state.queue.append(state.current)
                asyncio.run_coroutine_threadsafe(self._play_next(guild), self.bot.loop)

            state.mark_playback_started(seek_offset=0)
            vc.play(volume_source, after=after_playback)

            if state.text_channel:
                await state.disable_now_playing_view()
                view = MusicControlView(self, guild)
                msg = await state.text_channel.send(
                    embed=build_now_playing_embed(state),
                    view=view,
                )
                state.now_playing_message = msg
                state.now_playing_view = view

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Ses kanalında bottan başka kimse kalmazsa otomatik olarak ayrılır."""
        if member.bot:
            return

        vc = member.guild.voice_client
        if not vc or not vc.is_connected() or not vc.channel:
            return

        non_bot_members = [m for m in vc.channel.members if not m.bot]
        if len(non_bot_members) == 0:
            state = self.bot.get_state(member.guild)
            state.queue.clear()
            state.current = None
            state.skip_votes.clear()
            state.cancel_idle_timer()
            await state.disable_now_playing_view()
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            await vc.disconnect()

    # =========================================================================
    # OYNATMA VE ARAMA KOMUTLARI
    # =========================================================================

    @commands.hybrid_command(
        name="play",
        aliases=["cal", "p", "oynat", "ara", "search"],
        description="YouTube'da 10 sonuç arar veya doğrudan linkten müzik çalar.",
    )
    @app_commands.describe(sorgu="Şarkı adı (10 sonuç listelenir) veya doğrudan YouTube linki")
    async def play(self, ctx: commands.Context, *, sorgu: str) -> None:
        await ctx.defer()
        vc = await self._ensure_voice(ctx)
        if not vc:
            return

        state = self.bot.get_state(ctx.guild)
        state.text_channel = ctx.channel

        if _is_url(sorgu):
            try:
                tracks = await asyncio.to_thread(_extract_url_tracks_sync, sorgu, ctx.author)
            except Exception as exc:
                await ctx.send(f"❌ YouTube'dan bilgi alınırken hata oluştu: `{exc}`")
                return

            if not tracks:
                await ctx.send("❌ Verdiğin bağlantıdan şarkı bulunamadı.")
                return

            for track in tracks:
                state.queue.append(track)

            if len(tracks) == 1:
                track = tracks[0]
                if vc.is_playing() or vc.is_paused():
                    embed = discord.Embed(
                        title="➕ Sıraya Eklendi",
                        description=f"**[{track.title}]({track.webpage_url})**",
                        color=discord.Color.green(),
                    )
                    embed.add_field(name="Süre", value=track.formatted_duration, inline=True)
                    embed.add_field(name="Sıra", value=f"#{len(state.queue)}", inline=True)
                    if track.thumbnail:
                        embed.set_thumbnail(url=track.thumbnail)
                    await ctx.send(embed=embed)
                    await self._refresh_now_playing_card(state)
                else:
                    await ctx.send(f"🔎 **{track.title}** yükleniyor...")
            else:
                await ctx.send(
                    embed=discord.Embed(
                        title="📜 Oynatma Listesi Eklendi",
                        description=f"**{len(tracks)}** parça sıraya eklendi.",
                        color=discord.Color.green(),
                    )
                )
                await self._refresh_now_playing_card(state)

            if not vc.is_playing() and not vc.is_paused():
                await self._play_next(ctx.guild)
            return

        try:
            results = await asyncio.to_thread(
                _search_youtube_sync, sorgu, ctx.author, SEARCH_RESULT_LIMIT
            )
        except Exception as exc:
            await ctx.send(f"❌ YouTube araması sırasında hata oluştu: `{exc}`")
            return

        if not results:
            await ctx.send("❌ Aramanla eşleşen bir sonuç bulunamadı.")
            return

        lines = []
        for idx, track in enumerate(results, start=1):
            uploader = f" — *{track.uploader}*" if track.uploader else ""
            lines.append(
                f"`{idx}.` **[{_truncate(track.title, 70)}]({track.webpage_url})** "
                f"(`{track.formatted_duration}`){uploader}"
            )

        embed = discord.Embed(
            title=f"🔎 Arama Sonuçları: {sorgu}",
            description="\n".join(lines),
            color=discord.Color.blurple(),
        )
        embed.set_footer(text="Aşağıdaki menüden çalmak istediğin şarkıyı seç (60 saniye).")

        view = SearchSelectView(self, ctx.author, results)
        msg = await ctx.send(embed=embed, view=view)
        view.message = msg

    @commands.hybrid_command(
        name="pause",
        aliases=["durdur", "duraklat"],
        description="Çalan müziği duraklatır.",
    )
    async def pause(self, ctx: commands.Context) -> None:
        vc = ctx.guild.voice_client if ctx.guild else None
        if not vc or not vc.is_playing():
            await ctx.send("❌ Şu anda çalan bir müzik yok.")
            return
        state = self.bot.get_state(ctx.guild)
        if not self.has_dj_permission(ctx.author, state):
            await ctx.send("❌ Duraklatmak için DJ rolüne sahip olmalısın.")
            return
        vc.pause()
        state.mark_paused()
        await ctx.send("⏸️ Müzik duraklatıldı.")
        await self._refresh_now_playing_card(state)

    @commands.hybrid_command(
        name="resume",
        aliases=["devam"],
        description="Duraklatılan müziği devam ettirir.",
    )
    async def resume(self, ctx: commands.Context) -> None:
        vc = ctx.guild.voice_client if ctx.guild else None
        if not vc or not vc.is_paused():
            await ctx.send("❌ Duraklatılmış bir müzik yok.")
            return
        state = self.bot.get_state(ctx.guild)
        if not self.has_dj_permission(ctx.author, state):
            await ctx.send("❌ Devam ettirmek için DJ rolüne sahip olmalısın.")
            return
        vc.resume()
        state.mark_resumed()
        await ctx.send("▶️ Müzik devam ediyor.")
        await self._refresh_now_playing_card(state)

    @commands.hybrid_command(
        name="skip",
        aliases=["gec", "atla", "s", "voteskip"],
        description="Çalan şarkıyı geçer (DJ rolü varsa oylama yapar).",
    )
    async def skip(self, ctx: commands.Context) -> None:
        if not ctx.guild:
            return
        message = self.handle_skip_request(ctx.guild, ctx.author)
        await ctx.send(message)

    @commands.hybrid_command(
        name="seek",
        aliases=["sar", "git"],
        description="Çalan şarkıda belirtilen zamana atlar (ör: 1:30 veya 90).",
    )
    @app_commands.describe(zaman="Atlanacak zaman (ör: 1:30 veya 90)")
    async def seek(self, ctx: commands.Context, zaman: str) -> None:
        if not ctx.guild:
            return
        state = self.bot.get_state(ctx.guild)
        vc = ctx.guild.voice_client
        if not vc or not state.current or (not vc.is_playing() and not vc.is_paused()):
            await ctx.send("❌ Şu anda çalan bir şarkı yok.")
            return
        if not self.has_dj_permission(ctx.author, state):
            await ctx.send("❌ İleri/geri sarmak için DJ rolüne sahip olmalısın.")
            return

        target_sec = parse_timestamp(zaman)
        if target_sec is None:
            await ctx.send("❌ Geçersiz zaman biçimi. Örnek: `/seek 1:30` veya `/seek 90`")
            return
        if state.current.duration and target_sec >= state.current.duration:
            await ctx.send(
                f"❌ Şarkının süresi `{state.current.formatted_duration}`. Daha küçük bir zaman gir."
            )
            return

        await ctx.defer()
        await self._restart_current_at(ctx.guild, target_sec)
        await ctx.send(f"⏩ `{format_seconds(target_sec)}` zamanına atlandı.")

    @commands.hybrid_command(
        name="filter",
        aliases=["filtre", "efekt"],
        description="Ses efekti uygular (off, bassboost, nightcore, slowed, 8d, karaoke).",
    )
    @app_commands.describe(efekt="Uygulanacak ses efekti")
    @app_commands.choices(
        efekt=[
            app_commands.Choice(name="Normal (Kapalı)", value="off"),
            app_commands.Choice(name="Bass Boost", value="bassboost"),
            app_commands.Choice(name="Nightcore", value="nightcore"),
            app_commands.Choice(name="Slowed + Reverb", value="slowed"),
            app_commands.Choice(name="8D Audio", value="8d"),
            app_commands.Choice(name="Karaoke (Vokal Azalt)", value="karaoke"),
        ]
    )
    async def filter_cmd(self, ctx: commands.Context, efekt: str) -> None:
        if not ctx.guild:
            return
        await ctx.defer()
        _, message = await self.apply_filter(ctx.guild, ctx.author, efekt)
        await ctx.send(message)

    @commands.hybrid_command(
        name="autoplay",
        aliases=["radyo", "oto"],
        description="Sıra bittiğinde benzer şarkıları otomatik çalmayı açar/kapatır.",
    )
    async def autoplay(self, ctx: commands.Context) -> None:
        if not ctx.guild:
            return
        state = self.bot.get_state(ctx.guild)
        state.autoplay = not state.autoplay
        status = "**açıldı** 📻" if state.autoplay else "**kapatıldı**"
        await ctx.send(f"Otomatik Öneri (Radyo Modu) {status}.")
        await self._refresh_now_playing_card(state)

    @commands.hybrid_command(
        name="lyrics",
        aliases=["sozler", "soz"],
        description="Çalan şarkının veya yazdığın şarkının sözlerini getirir.",
    )
    @app_commands.describe(sarki="İsteğe bağlı şarkı adı (boş bırakırsan çalan şarkı aranır)")
    async def lyrics_cmd(self, ctx: commands.Context, *, sarki: Optional[str] = None) -> None:
        if not ctx.guild:
            return
        query = sarki
        if not query:
            state = self.bot.get_state(ctx.guild)
            if not state.current:
                await ctx.send("❌ Çalan bir şarkı yok. Şarkı adı yazarak dene: `/lyrics <şarkı>`")
                return
            query = state.current.title

        await ctx.defer()
        result = await fetch_lyrics(query)
        if not result:
            await ctx.send(f"❌ **{query}** için şarkı sözü bulunamadı.")
            return

        header = result["track_name"]
        if result["artist_name"]:
            header = f"{result['artist_name']} - {header}"
        embed = discord.Embed(
            title=f"📝 {header}",
            description=_truncate(result["lyrics"], 3900),
            color=discord.Color.teal(),
        )
        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="stop",
        aliases=["cik", "leave", "bitir"],
        description="Müziği durdurur, sırayı temizler ve ses kanalından ayrılır.",
    )
    async def stop(self, ctx: commands.Context) -> None:
        vc = ctx.guild.voice_client if ctx.guild else None
        if not vc:
            await ctx.send("❌ Bot zaten bir ses kanalında değil.")
            return
        state = self.bot.get_state(ctx.guild)
        if not self.has_dj_permission(ctx.author, state):
            await ctx.send("❌ Müziği tamamen durdurmak için DJ rolüne sahip olmalısın.")
            return

        state.queue.clear()
        state.current = None
        state.loop_mode = "off"
        state.skip_votes.clear()
        state.cancel_idle_timer()
        await state.disable_now_playing_view()
        if vc.is_playing() or vc.is_paused():
            vc.stop()
        await vc.disconnect()
        await ctx.send("⏹️ Müzik durduruldu ve ses kanalından ayrıldım.")

    @commands.hybrid_command(
        name="queue",
        aliases=["sira", "q"],
        description="Bekleyen müzik sırasını sayfalı olarak gösterir.",
    )
    async def queue(self, ctx: commands.Context) -> None:
        if not ctx.guild:
            return
        state = self.bot.get_state(ctx.guild)
        if not state.current and not state.queue:
            await ctx.send("📭 Müzik sırası şu an boş.")
            return
        embed, page, _ = build_queue_page_embed(state, 0)
        view = QueuePaginationView(state, page)
        await ctx.send(embed=embed, view=view)

    @commands.hybrid_command(
        name="nowplaying",
        aliases=["simdi", "np"],
        description="Çalan şarkıyı ilerleme çubuğu ve kontrol butonlarıyla gösterir.",
    )
    async def nowplaying(self, ctx: commands.Context) -> None:
        if not ctx.guild:
            return
        state = self.bot.get_state(ctx.guild)
        if not state.current:
            await ctx.send("❌ Şu anda çalan bir şarkı yok.")
            return

        await state.disable_now_playing_view()
        view = MusicControlView(self, ctx.guild)
        msg = await ctx.send(embed=build_now_playing_embed(state), view=view)
        state.now_playing_message = msg
        state.now_playing_view = view

    @commands.hybrid_command(
        name="volume",
        aliases=["ses", "vol"],
        description="Ses seviyesini 1 ile 100 arasında ayarlar.",
    )
    @app_commands.describe(seviye="Ses seviyesi (1-100 arası)")
    async def volume(self, ctx: commands.Context, seviye: int) -> None:
        if not ctx.guild:
            return
        if not 1 <= seviye <= 100:
            await ctx.send("❌ Ses seviyesi **1** ile **100** arasında olmalıdır.")
            return

        state = self.bot.get_state(ctx.guild)
        state.volume = seviye / 100.0
        vc = ctx.guild.voice_client
        if vc and vc.source and isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = state.volume

        await ctx.send(f"🔊 Ses seviyesi **%{seviye}** olarak ayarlandı.")
        await self._refresh_now_playing_card(state)

    @commands.hybrid_command(
        name="loop",
        aliases=["dongu"],
        description="Döngü modunu değiştirir (off / track / queue).",
    )
    @app_commands.describe(mod="Döngü modu: off, track veya queue")
    @app_commands.choices(
        mod=[
            app_commands.Choice(name="Kapalı (off)", value="off"),
            app_commands.Choice(name="Tek Parça (track)", value="track"),
            app_commands.Choice(name="Tüm Sıra (queue)", value="queue"),
        ]
    )
    async def loop(self, ctx: commands.Context, mod: str) -> None:
        if not ctx.guild:
            return
        state = self.bot.get_state(ctx.guild)
        if not self.has_dj_permission(ctx.author, state):
            await ctx.send("❌ Döngü modunu değiştirmek için DJ rolüne sahip olmalısın.")
            return
        mod = mod.lower()
        if mod not in {"off", "track", "queue"}:
            await ctx.send("❌ Geçerli modlar: `off`, `track`, `queue`")
            return

        state.loop_mode = mod
        labels = {
            "off": "🔁 Döngü **kapatıldı**.",
            "track": "🔂 **Tek parça** döngüsü açıldı.",
            "queue": "🔁 **Tüm sıra** döngüsü açıldı.",
        }
        await ctx.send(labels[mod])
        await self._refresh_now_playing_card(state)

    @commands.hybrid_command(
        name="shuffle",
        aliases=["karistir"],
        description="Sıradaki şarkıları karıştırır.",
    )
    async def shuffle(self, ctx: commands.Context) -> None:
        if not ctx.guild:
            return
        state = self.bot.get_state(ctx.guild)
        if not self.has_dj_permission(ctx.author, state):
            await ctx.send("❌ Sırayı karıştırmak için DJ rolüne sahip olmalısın.")
            return
        if len(state.queue) < 2:
            await ctx.send("❌ Karıştırmak için sırada en az 2 şarkı olmalı.")
            return

        items = list(state.queue)
        random.shuffle(items)
        state.queue = deque(items)
        await ctx.send("🔀 Müzik sırası karıştırıldı.")

    @commands.hybrid_command(
        name="remove",
        aliases=["kaldir"],
        description="Sıradaki belirli numaradaki şarkıyı kaldırır.",
    )
    @app_commands.describe(numara="Sıradan kaldırılacak şarkının numarası (1'den başlar)")
    async def remove(self, ctx: commands.Context, numara: int) -> None:
        if not ctx.guild:
            return
        state = self.bot.get_state(ctx.guild)
        if not self.has_dj_permission(ctx.author, state):
            await ctx.send("❌ Sıradan şarkı silmek için DJ rolüne sahip olmalısın.")
            return
        if not 1 <= numara <= len(state.queue):
            await ctx.send(f"❌ Geçersiz sıra numarası. (1 - {len(state.queue)} arası girin)")
            return

        items = list(state.queue)
        removed = items.pop(numara - 1)
        state.queue = deque(items)
        await ctx.send(f"🗑️ **{removed.title}** sıradan kaldırıldı.")
        await self._refresh_now_playing_card(state)

    # =========================================================================
    # DJ ROLÜ AYARLARI
    # =========================================================================

    @commands.hybrid_command(
        name="djrol",
        description="Sunucu için DJ rolü ayarlar (boş bırakırsan DJ kısıtlamasını kaldırır).",
    )
    @app_commands.describe(rol="DJ yetkisi verilecek rol (kaldırmak için boş bırak)")
    async def djrol(self, ctx: commands.Context, rol: Optional[discord.Role] = None) -> None:
        if not ctx.guild or not isinstance(ctx.author, discord.Member):
            return
        if not (ctx.author.guild_permissions.manage_guild or ctx.author.guild_permissions.administrator):
            await ctx.send("❌ DJ rolünü yalnızca **Sunucuyu Yönet** yetkisine sahip kişiler değiştirebilir.")
            return

        if rol is None:
            self.bot.storage.set_dj_role(ctx.guild.id, None)
            await ctx.send("🔓 DJ rolü kısıtlaması kaldırıldı. Artık herkes tam kontrol sahibi.")
        else:
            self.bot.storage.set_dj_role(ctx.guild.id, rol.id)
            await ctx.send(
                f"🎧 DJ rolü {rol.mention} olarak ayarlandı. "
                f"Diğer kullanıcılar şarkı geçmek için `/skip` veya `⏭️ Geç` butonuyla oylama yapabilir."
            )

    # =========================================================================
    # FAVORİLER VE ÖZEL ÇALMA LİSTELERİ (SQLite)
    # =========================================================================

    @commands.hybrid_command(
        name="favoriler",
        aliases=["favlar"],
        description="Kayıtlı favori şarkılarını listeler.",
    )
    async def favoriler(self, ctx: commands.Context) -> None:
        favs = self.bot.storage.get_favorites(ctx.author.id)
        if not favs:
            await ctx.send("💔 Henüz favori şarkın yok. Çalan şarkıyı `❤️ Favori` butonuyla ekleyebilirsin.")
            return

        lines = [
            f"`{i}.` [{_truncate(f['title'], 65)}]({f['url']}) (`{format_seconds(f['duration'])}`)"
            for i, f in enumerate(favs[:20], start=1)
        ]
        if len(favs) > 20:
            lines.append(f"...ve **{len(favs) - 20}** favori daha.")

        embed = discord.Embed(
            title=f"❤️ {ctx.author.display_name} — Favoriler ({len(favs)})",
            description="\n".join(lines),
            color=discord.Color.red(),
        )
        embed.set_footer(text="Tümünü çalmak için: /favori_cal • Silmek için: /favori_sil <no>")
        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="favori_cal",
        aliases=["favcal"],
        description="Kayıtlı tüm favori şarkılarını sıraya ekleyip çalar.",
    )
    async def favori_cal(self, ctx: commands.Context) -> None:
        await ctx.defer()
        vc = await self._ensure_voice(ctx)
        if not vc:
            return
        favs = self.bot.storage.get_favorites(ctx.author.id)
        if not favs:
            await ctx.send("💔 Çalınacak favori şarkın yok.")
            return

        state = self.bot.get_state(ctx.guild)
        state.text_channel = ctx.channel
        for item in favs:
            state.queue.append(
                Track(
                    title=item["title"],
                    webpage_url=item["url"],
                    requester_name=ctx.author.mention,
                    requester_id=ctx.author.id,
                    duration=item["duration"],
                    uploader=item["uploader"],
                    video_id=_extract_video_id(item["url"]),
                )
            )
        await ctx.send(f"❤️ **{len(favs)}** favori şarkın sıraya eklendi!")
        if not vc.is_playing() and not vc.is_paused():
            await self._play_next(ctx.guild)
        else:
            await self._refresh_now_playing_card(state)

    @commands.hybrid_command(
        name="favori_sil",
        aliases=["favsil"],
        description="Favorilerinden belirli numaradaki şarkıyı siler.",
    )
    @app_commands.describe(numara="Favori listesindeki şarkı numarası")
    async def favori_sil(self, ctx: commands.Context, numara: int) -> None:
        removed = self.bot.storage.remove_favorite_by_index(ctx.author.id, numara)
        if not removed:
            await ctx.send("❌ Geçersiz favori numarası. Önce `/favoriler` ile numaralara bak.")
            return
        await ctx.send(f"🗑️ **{removed}** favorilerinden silindi.")

    @commands.hybrid_command(
        name="playlist_kaydet",
        aliases=["plkaydet"],
        description="Çalan şarkı ve mevcut sırayı özel çalma listesi olarak kaydeder.",
    )
    @app_commands.describe(isim="Çalma listesine vereceğin isim")
    async def playlist_kaydet(self, ctx: commands.Context, *, isim: str) -> None:
        if not ctx.guild:
            return
        state = self.bot.get_state(ctx.guild)
        tracks: list[dict] = []
        if state.current:
            tracks.append(state.current.to_storage_dict())
        for t in state.queue:
            tracks.append(t.to_storage_dict())

        if not tracks:
            await ctx.send("❌ Kaydedilecek aktif şarkı veya sıra bulunamadı.")
            return

        count = self.bot.storage.save_playlist(ctx.author.id, isim, tracks)
        await ctx.send(f"💾 **{isim.strip()}** çalma listesi **{count}** şarkıyla kaydedildi!")

    @commands.hybrid_command(
        name="playlist_cal",
        aliases=["plcal"],
        description="Daha önce kaydettiğin özel çalma listesini çalar.",
    )
    @app_commands.describe(isim="Çalınacak çalma listesinin ismi")
    async def playlist_cal(self, ctx: commands.Context, *, isim: str) -> None:
        await ctx.defer()
        vc = await self._ensure_voice(ctx)
        if not vc:
            return
        items = self.bot.storage.get_playlist_tracks(ctx.author.id, isim)
        if items is None:
            await ctx.send(f"❌ **{isim}** adında kayıtlı bir çalma listen yok. (`/playlistler`)")
            return
        if not items:
            await ctx.send("❌ Bu çalma listesi boş.")
            return

        state = self.bot.get_state(ctx.guild)
        state.text_channel = ctx.channel
        for item in items:
            state.queue.append(
                Track(
                    title=item["title"],
                    webpage_url=item["url"],
                    requester_name=ctx.author.mention,
                    requester_id=ctx.author.id,
                    duration=item["duration"],
                    uploader=item["uploader"],
                    video_id=_extract_video_id(item["url"]),
                )
            )
        await ctx.send(f"📜 **{isim.strip()}** listesinden **{len(items)}** şarkı sıraya eklendi!")
        if not vc.is_playing() and not vc.is_paused():
            await self._play_next(ctx.guild)
        else:
            await self._refresh_now_playing_card(state)

    @commands.hybrid_command(
        name="playlistler",
        aliases=["pller"],
        description="Kayıtlı özel çalma listelerini gösterir.",
    )
    async def playlistler(self, ctx: commands.Context) -> None:
        lists = self.bot.storage.get_playlists(ctx.author.id)
        if not lists:
            await ctx.send("📭 Henüz kayıtlı çalma listen yok. `/playlist_kaydet <isim>` ile oluşturabilirsin.")
            return

        lines = [f"• **{p['name']}** — `{p['track_count']}` şarkı" for p in lists]
        embed = discord.Embed(
            title=f"📂 {ctx.author.display_name} — Çalma Listeleri",
            description="\n".join(lines),
            color=discord.Color.blurple(),
        )
        embed.set_footer(text="Çalmak için: /playlist_cal <isim> • Silmek için: /playlist_sil <isim>")
        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="playlist_sil",
        aliases=["plsil"],
        description="Kayıtlı özel çalma listesini siler.",
    )
    @app_commands.describe(isim="Silinecek çalma listesinin ismi")
    async def playlist_sil(self, ctx: commands.Context, *, isim: str) -> None:
        deleted = self.bot.storage.delete_playlist(ctx.author.id, isim)
        if not deleted:
            await ctx.send(f"❌ **{isim}** adında bir çalma listen bulunamadı.")
            return
        await ctx.send(f"🗑️ **{isim.strip()}** çalma listesi silindi.")

    # =========================================================================
    # YARDIM
    # =========================================================================

    @commands.hybrid_command(
        name="yardim",
        aliases=["help"],
        description="Tüm müzik botu komutlarını listeler.",
    )
    async def yardim(self, ctx: commands.Context) -> None:
        embed = discord.Embed(
            title="🎧 Gelişmiş YouTube Müzik Botu Komutları",
            description="Komutları `/` (slash), `!` önekiyle veya **Şimdi Çalıyor** butonlarıyla kullanabilirsin.",
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="🎵 Oynatma & Arama",
            value=(
                "`/play <sorgu/link>` — 10 sonuç arar veya link çalar\n"
                "`/pause` • `/resume` • `/skip` • `/stop`\n"
                "`/seek <1:30>` — Şarkıda ileri/geri sarar\n"
                "`/queue` • `/nowplaying` • `/shuffle` • `/remove <no>`"
            ),
            inline=False,
        )
        embed.add_field(
            name="🎛️ Ses & Akıllı Özellikler",
            value=(
                "`/volume <1-100>` — Ses seviyesi\n"
                "`/filter <efekt>` — Bass Boost, Nightcore, Slowed, 8D, Karaoke\n"
                "`/loop <off|track|queue>` — Döngü modu\n"
                "`/autoplay` — Sıra bitince benzer şarkıları otomatik çalar\n"
                "`/lyrics [şarkı]` — Şarkı sözlerini gösterir"
            ),
            inline=False,
        )
        embed.add_field(
            name="❤️ Favoriler & Çalma Listeleri",
            value=(
                "`/favoriler` • `/favori_cal` • `/favori_sil <no>`\n"
                "`/playlist_kaydet <isim>` • `/playlist_cal <isim>`\n"
                "`/playlistler` • `/playlist_sil <isim>`"
            ),
            inline=False,
        )
        embed.add_field(
            name="🛡️ Sunucu Yönetimi",
            value="`/djrol [rol]` — DJ rolü belirler (diğerleri için oylamalı geçme açılır)",
            inline=False,
        )
        await ctx.send(embed=embed)


def main() -> None:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    prefix = os.getenv("COMMAND_PREFIX", "!").strip() or "!"

    if not token or token == "BURAYA_BOT_TOKENINIZI_YAZIN":
        print(
            "\n[HATA] DISCORD_TOKEN ayarlanmamış!\n"
            "Lütfen proje klasöründeki '.env' dosyasını açıp Discord Developer Portal'dan\n"
            "aldığınız bot tokenini DISCORD_TOKEN=... kısmına yapıştırın.\n"
        )
        raise SystemExit(1)

    if not shutil.which("ffmpeg"):
        logger.warning("UYARI: 'ffmpeg' PATH üzerinde bulunamadı! Ses çalmayabilir.")
    if not any(v.get("path") for v in _YTDL_JS_RUNTIMES.values()):
        logger.warning(
            "UYARI: 'deno' veya 'node' bulunamadı! YouTube 'Requested format is not available' hatası verebilir. "
            "Çözüm: pip install deno yt-dlp-ejs"
        )
    else:
        logger.info("YouTube JS çalışma zamanı aktif: %s", list(_YTDL_JS_RUNTIMES.keys()))

    bot = MusicBot(command_prefix=prefix)
    bot.run(token)


if __name__ == "__main__":
    main()

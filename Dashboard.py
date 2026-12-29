"""Interactive Steam library dashboard.

Streamlit runs this file from top to bottom whenever a user interacts with the
page. Functions near the top prepare Steam data and reusable displays; the
bottom half builds the page and reacts to the user's choices.
"""

# Standard-library tools handle text, HTML, dates, and image bytes.
import base64
from collections import deque
from io import BytesIO
from html import unescape as html_unescape
import re
from datetime import datetime
from html import escape as html_escape
from html.parser import HTMLParser
from urllib.parse import urljoin
# Third-party packages: Pillow edits icons, requests calls Steam, pandas stores
# game data in tables, and Streamlit builds the web page.
from PIL import Image
import requests
import pandas as pd
import streamlit as st


# Steam API addresses live here so the request functions below can reuse them.
STEAM_OWNED_GAMES_URL = (
    "https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/"
)
STEAM_RECENT_GAMES_URL = (
    "https://api.steampowered.com/IPlayerService/GetRecentlyPlayedGames/v1/"
)
STEAM_PLAYER_ACHIEVEMENTS_URL = (
    "https://api.steampowered.com/ISteamUserStats/GetPlayerAchievements/v1/"
)
STEAM_GAME_ACHIEVEMENTS_URL = (
    "https://api.steampowered.com/ISteamUserStats/GetSchemaForGame/v2/"
)
STEAM_GAME_DISPLAY_ACHIEVEMENTS_URL = (
    "https://api.steampowered.com/IPlayerService/GetGameAchievements/v1/"
)
STEAM_PLAYER_SUMMARIES_URL = "https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/"
STEAM_LEVEL_URL = "https://api.steampowered.com/IPlayerService/GetSteamLevel/v1/"
STEAM_BADGES_URL = "https://api.steampowered.com/IPlayerService/GetBadges/v1/"
STEAM_FRIEND_LIST_URL = "https://api.steampowered.com/ISteamUser/GetFriendList/v1/"
STEAM_GLOBAL_ACHIEVEMENTS_URL = (
    "https://api.steampowered.com/ISteamUserStats/"
    "GetGlobalAchievementPercentagesForApp/v2/"
)


# Achievement errors get their own types so the page can show a useful message.
class SteamAchievementError(Exception):
    """A safe, readable explanation for a Steam achievement response issue."""


class SteamAchievementHTTPError(SteamAchievementError):
    def __init__(self, endpoint, status):
        self.endpoint = endpoint
        self.status = status
        super().__init__(f"{endpoint} returned HTTP {status}.")


class SteamBadgePageParser(HTMLParser):
    """Read badge names and image links from Steam's public badge page."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.badges = []
        self.current = None
        self.row_depth = 0
        self.reading_title = None
        self.pending_appid = None
        self.pending_badgeid = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set(attrs.get("class", "").split())
        if tag == "div":
            if "badge_row_inner" in classes:
                self.current = {"name": "", "image_url": "", "appid": None, "badgeid": None}
                self.row_depth = 1
                self.current["appid"] = self.pending_appid
                self.current["badgeid"] = self.pending_badgeid
                self.pending_appid = None
                self.pending_badgeid = None
            elif self.current is not None:
                self.row_depth += 1
            if self.current is not None:
                if "badge_info_title" in classes:
                    self.reading_title = "info"
                elif "badge_title" in classes:
                    self.reading_title = "title"

        if tag == "a" and "badge_row_overlay" in classes:
            href = attrs.get("href", "")
            app_match = re.search(r"/gamecards/(\d+)", href)
            badge_match = re.search(r"/badges/(\d+)", href)
            appid = int(app_match.group(1)) if app_match else None
            badgeid = int(badge_match.group(1)) if badge_match else None
            if self.current is not None:
                self.current["appid"] = appid or self.current.get("appid")
                self.current["badgeid"] = badgeid or self.current.get("badgeid")
            elif self.badges:
                last_badge = self.badges[-1]
                if appid and last_badge.get("appid") is None and last_badge.get("badgeid") is None:
                    last_badge["appid"] = appid
                elif badgeid and last_badge.get("appid") is None and last_badge.get("badgeid") is None:
                    last_badge["badgeid"] = badgeid
                else:
                    self.pending_appid = appid
                    self.pending_badgeid = badgeid
            else:
                self.pending_appid = appid
                self.pending_badgeid = badgeid
        elif self.current is not None and tag == "img" and "badge_icon" in classes:
            image_url = (
                attrs.get("data-delayed-image")
                or attrs.get("data-src")
                or attrs.get("src", "")
            )
            if image_url and not any(marker in image_url.lower() for marker in ("blank.gif", "spacer.gif", "pixel.gif")):
                self.current["image_url"] = urljoin(
                    "https://steamcommunity.com/", image_url
                )

    def handle_data(self, data):
        if self.current is not None and self.reading_title:
            key = "info_name" if self.reading_title == "info" else "title_name"
            self.current[key] = self.current.get(key, "") + data

    def handle_endtag(self, tag):
        if tag == "div" and self.current is not None:
            if self.reading_title:
                self.reading_title = None
            self.row_depth -= 1
            if self.row_depth <= 0:
                self.current["name"] = (
                    self.current.get("info_name") or self.current.get("title_name", "")
                ).strip()
                self.current["name"] = re.sub(
                    r"\s*View Details\s*$", "", self.current["name"], flags=re.IGNORECASE
                )
                self.badges.append(self.current)
                self.current = None
                self.row_depth = 0


def get_steam_json(url, params):
    """Request JSON from Steam and return the decoded response."""
    response = requests.get(url, params=params, timeout=20)
    response.raise_for_status()
    return response.json()


def load_badge_page_details(steam_id):
    """Get badge names and icons that Steam's badges API does not include."""
    response = requests.get(
        f"https://steamcommunity.com/profiles/{steam_id}/badges/",
        params={"l": "english"},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=10,
    )
    response.raise_for_status()
    parser = SteamBadgePageParser()
    parser.feed(response.text)
    return parser.badges


def load_profile_data(api_key, steam_id):
    """Load profile, level, badge, and friend information for one Steam user."""
    profile_data = {
        "profile": None,
        "level": None,
        "badges": [],
        "xp": {},
        "friends": [],
        "friend_count": 0,
        "errors": {},
    }
    auth_params = {"key": api_key, "steamid": steam_id}

    try:
        summary = get_steam_json(
            STEAM_PLAYER_SUMMARIES_URL,
            {"key": api_key, "steamids": steam_id},
        )
        players = summary.get("response", {}).get("players", [])
        profile_data["profile"] = players[0] if players else None
    except (requests.exceptions.RequestException, ValueError):
        profile_data["errors"]["profile"] = "Steam profile details could not be loaded."

    try:
        level_data = get_steam_json(STEAM_LEVEL_URL, auth_params)
        profile_data["level"] = level_data.get("response", {}).get("player_level")
    except (requests.exceptions.RequestException, ValueError):
        profile_data["errors"]["level"] = "Steam level could not be loaded."

    try:
        badge_data = get_steam_json(STEAM_BADGES_URL, auth_params).get("response", {})
        profile_data["badges"] = badge_data.get("badges", [])
        profile_data["xp"] = {
            "total": badge_data.get("player_xp", 0),
            "current_level_start": badge_data.get("player_xp_needed_current_level", 0),
            "to_next_level": badge_data.get("player_xp_needed_to_level_up", 0),
        }
        if profile_data["level"] is None:
            profile_data["level"] = badge_data.get("player_level")
    except (requests.exceptions.RequestException, ValueError):
        profile_data["errors"]["badges"] = "Steam badges could not be loaded."

    if profile_data["badges"]:
        try:
            badge_details = load_badge_page_details(steam_id)
            for badge in profile_data["badges"]:
                matching_detail = next(
                    (
                        detail
                        for detail in badge_details
                        if badge.get("appid") is not None
                        and detail.get("appid") == int(badge["appid"])
                    ),
                    None,
                )
                if matching_detail is None:
                    matching_detail = next(
                        (
                            detail
                            for detail in badge_details
                            if detail.get("badgeid") == int(badge.get("badgeid", -1))
                        ),
                        None,
                    )
                if matching_detail:
                    badge["display_name"] = matching_detail.get("name", "")
                    badge["icon_url"] = matching_detail.get("image_url", "")
        except (requests.exceptions.RequestException, ValueError):
            pass

    try:
        friend_data = get_steam_json(
            STEAM_FRIEND_LIST_URL,
            {**auth_params, "relationship": "friend"},
        )
        friends = friend_data.get("friendslist", {}).get("friends", [])
        profile_data["friend_count"] = len(friends)
        friend_ids = [friend.get("steamid") for friend in friends[:12] if friend.get("steamid")]
        if friend_ids:
            friend_summaries = get_steam_json(
                STEAM_PLAYER_SUMMARIES_URL,
                {"key": api_key, "steamids": ",".join(friend_ids)},
            )
            profile_data["friends"] = friend_summaries.get("response", {}).get("players", [])
    except (requests.exceptions.RequestException, ValueError):
        profile_data["errors"]["friends"] = (
            "Friend list is private or Steam could not load it."
        )

    return profile_data


def game_icon_url(game):
    """Build the Steam image address for a game's small library icon."""
    icon_hash = game.get("img_icon_url")
    app_id = game.get("appid")
    if not icon_hash or not app_id:
        return ""
    return (
        "https://media.steampowered.com/steamcommunity/public/images/apps/"
        f"{app_id}/{icon_hash}.jpg"
    )


@st.cache_data(ttl=86400, show_spinner=False)
def icon_with_transparent_black_background(icon_url):
    """Make only near-black pixels connected to an icon's outside transparent."""
    if not icon_url.startswith(("http://", "https://")):
        return icon_url
    try:
        response = requests.get(icon_url, timeout=10)
        response.raise_for_status()
        image = Image.open(BytesIO(response.content)).convert("RGBA")
        pixels = image.load()
        width, height = image.size
        visited = bytearray(width * height)
        queue = deque()

        def enqueue_if_background(x, y):
            position = y * width + x
            if visited[position]:
                return
            visited[position] = 1
            red, green, blue, alpha = pixels[x, y]
            if alpha and max(red, green, blue) <= 32:
                queue.append((x, y))

        for x in range(width):
            enqueue_if_background(x, 0)
            if height > 1:
                enqueue_if_background(x, height - 1)
        for y in range(1, height - 1):
            enqueue_if_background(0, y)
            if width > 1:
                enqueue_if_background(width - 1, y)

        while queue:
            x, y = queue.popleft()
            red, green, blue, _ = pixels[x, y]
            pixels[x, y] = (red, green, blue, 0)
            for next_x, next_y in (
                (x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)
            ):
                if 0 <= next_x < width and 0 <= next_y < height:
                    enqueue_if_background(next_x, next_y)

        output = BytesIO()
        image.save(output, format="PNG")
        encoded = base64.b64encode(output.getvalue()).decode("ascii")
        return f"data:image/png;base64,{encoded}"
    except (requests.exceptions.RequestException, OSError, ValueError):
        return icon_url


def game_cover_url(app_id):
    """Build the Steam image address for a game's larger cover picture."""
    if pd.isna(app_id):
        return ""
    return f"https://cdn.cloudflare.steamstatic.com/steam/apps/{int(app_id)}/header.jpg"


def format_hours(hours):
    """Show a playtime number with sensible rounding and zero handling."""
    hours = float(hours or 0)
    if hours <= 0:
        return "0 hours"
    if hours < 0.1:
        return "less than 0.1 hours"
    return f"{hours:.1f} hours"


def format_last_played(timestamp, playtime_hours):
    """Format Steam's optional Unix timestamp using the computer's local time."""
    has_playtime = pd.notna(playtime_hours) and playtime_hours > 0
    missing_date = "Date unavailable" if has_playtime else "Never played"
    if pd.isna(timestamp) or not timestamp:
        return missing_date
    try:
        timestamp = float(timestamp)
        if timestamp <= 0:
            return missing_date
        # Steam normally provides seconds, but responses can also contain a
        # millisecond, microsecond, or nanosecond Unix timestamp.
        if timestamp > 100_000_000_000_000_000:
            timestamp /= 1_000_000_000
        elif timestamp > 100_000_000_000_000:
            timestamp /= 1_000_000
        elif timestamp > 100_000_000_000:
            timestamp /= 1000
        local_time = datetime.fromtimestamp(timestamp).astimezone()
        return f"{local_time.strftime('%b %d, %Y at')} {local_time.strftime('%I:%M %p').lstrip('0')}"
    except (OverflowError, OSError, TypeError, ValueError):
        return "Date unavailable"


def clean_achievement_text(value):
    """Clean Steam's localized achievement strings before putting them in a table."""
    text = html_unescape(str(value or ""))
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]*>", "", text)
    return "\n".join(line.strip() for line in text.splitlines()).strip()


def format_global_completion(value):
    """Turn an achievement percentage into readable text."""
    if value is None or pd.isna(value):
        return "-"
    try:
        return f"{float(value):.1f}%"
    except (TypeError, ValueError):
        return str(value)


def fixed_table_html(table_df, column_widths, image_columns=()):
    """Build a fixed-width HTML table for badges and achievements."""
    parts = [
        '<table style="width:100%;table-layout:fixed;border-collapse:collapse;'
        'font-size:14px;color:#e5e9ef;background:#17202b">',
        "<colgroup>",
    ]
    for width in column_widths:
        parts.append(f'<col style="width:{width}%">')
    parts.append("</colgroup><thead><tr>")
    for column in table_df.columns:
        parts.append(
            '<th style="padding:8px;text-align:left;vertical-align:top;'
            'border-bottom:1px solid #405060;background:#1b2838;">'
            f"{html_escape(str(column))}</th>"
        )
    parts.append("</tr></thead><tbody>")
    for row in table_df.itertuples(index=False, name=None):
        parts.append("<tr>")
        for column, value in zip(table_df.columns, row):
            if value is None or pd.isna(value):
                cell = ""
            elif column in image_columns:
                image_url = html_escape(str(value), quote=True)
                cell = (
                    f'<img src="{image_url}" alt="" '
                    'style="width:48px;height:48px;object-fit:contain;display:block;">'
                )
            else:
                cell = html_escape(str(value))
            parts.append(
                '<td style="padding:8px;vertical-align:middle;overflow-wrap:anywhere;'
                'border-bottom:1px solid #344454;white-space:pre-wrap;">'
                f"{cell}</td>"
            )
        parts.append("</tr>")
    parts.append("</tbody></table>")
    return "".join(parts)


def placeholder_icon(letter, color):
    """Make a small fallback picture when Steam has no badge icon."""
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" '
        'viewBox="0 0 64 64">'
        f'<rect width="64" height="64" rx="12" fill="{color}"/>'
        '<path d="M10 40h44l-4 12H14z" fill="#17202b" opacity=".55"/>'
        f'<text x="32" y="38" text-anchor="middle" '
        'font-family="Arial,sans-serif" font-size="25" font-weight="bold" '
        'fill="white">'
        f"{letter}</text></svg>"
    )
    encoded_svg = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded_svg}"


def show_static_image(image_url, width_px=None):
    """Display an image without Streamlit's click-to-fullscreen viewer."""
    if not image_url:
        return
    width_style = f"width:{int(width_px)}px;max-width:100%;" if width_px else "width:100%;"
    st.markdown(
        f'<img src="{html_escape(str(image_url), quote=True)}" '
        f'style="{width_style}height:auto;object-fit:contain;display:block;">',
        unsafe_allow_html=True,
    )


def show_shiny_progress(value, label="Progress"):
    """Draw a non-animated colored progress bar."""
    progress = min(max(float(value), 0.0), 1.0)
    st.markdown(
        '<div class="shiny-progress-track" role="progressbar" '
        f'aria-label="{html_escape(str(label), quote=True)}" '
        f'aria-valuenow="{round(progress * 100)}" '
        'aria-valuemin="0" aria-valuemax="100">'
        f'<div class="shiny-progress-fill" style="width:{progress * 100:.1f}%;"></div>'
        '</div>',
        unsafe_allow_html=True,
    )


def load_game_achievements(api_key, steam_id, app_id):
    """Combine Steam's game list, player progress, and global percentages."""
    shared_params = {"key": api_key, "appid": app_id, "l": "english"}

    schema_response = requests.get(
        STEAM_GAME_ACHIEVEMENTS_URL,
        params=shared_params,
        timeout=20,
    )
    if not schema_response.ok:
        raise SteamAchievementHTTPError("Game achievement list", schema_response.status_code)

    player_params = {**shared_params, "steamid": steam_id}
    player_response = requests.get(
        STEAM_PLAYER_ACHIEVEMENTS_URL,
        params=player_params,
        timeout=20,
    )
    if player_response.status_code == 400:
        raise SteamAchievementError("This game has no achievements.")
    if not player_response.ok:
        raise SteamAchievementHTTPError("Your achievement progress", player_response.status_code)

    schema_data = schema_response.json()
    game_info = schema_data.get("game", {})
    if not game_info:
        raise SteamAchievementError(
            "Steam did not provide achievement details for this game. "
            "This game may not have achievements, or its data may be unavailable."
        )

    available_stats = game_info.get("availableGameStats") or {}
    schema = available_stats.get("achievements", [])
    if not schema:
        raise SteamAchievementError(
            "Steam says this game has no published achievement list."
        )

    # This Steam endpoint includes localized descriptions for hidden achievements,
    # which the older GetSchemaForGame endpoint often leaves blank.
    display_by_name = {}
    try:
        display_response = get_steam_json(
            STEAM_GAME_DISPLAY_ACHIEVEMENTS_URL,
            {"key": api_key, "appid": app_id, "language": "english"},
        )
        display_data = display_response.get("response", display_response)
        display_by_name = {
            item.get("internal_name"): item
            for item in display_data.get("achievements", [])
            if item.get("internal_name")
        }
    except (requests.exceptions.RequestException, ValueError, AttributeError):
        pass

    player_data = player_response.json()
    player_info = player_data.get("playerstats", {})
    if player_info.get("success") is False:
        reason = player_info.get("error", "Steam could not provide this player's stats.")
        raise SteamAchievementError(str(reason))

    player_achievements = player_info.get("achievements", [])
    if not player_achievements:
        raise SteamAchievementError(
            "Steam has achievement details for this game, but returned no player "
            "achievement data. Check that your Steam profile and game details are public."
        )
    unlocked_by_name = {
        item.get("apiname"): item
        for item in player_achievements
        if item.get("apiname")
    }

    global_by_name = {}
    try:
        global_data = get_steam_json(
            STEAM_GLOBAL_ACHIEVEMENTS_URL,
            {"gameid": app_id},
        )
        global_rows = global_data.get("achievementpercentages", {}).get(
            "achievements", []
        )
        global_by_name = {
            item.get("name"): item.get("percent")
            for item in global_rows
            if item.get("name")
        }
    except (requests.exceptions.RequestException, ValueError):
        pass

    achievement_rows = []
    for item in schema:
        api_name = item.get("name", "")
        display_item = display_by_name.get(api_name, {})
        player_item = unlocked_by_name.get(api_name, {})
        unlocked = bool(player_item.get("achieved", 0))
        display_name = display_item.get("localized_name") or item.get("displayName") or api_name or "Achievement"
        description = display_item.get("localized_desc") or item.get("description") or ""
        achievement_rows.append(
            {
                "Icon": item.get("icon") if unlocked else item.get("icongray", ""),
                "Achievement": clean_achievement_text(display_name),
                "Description": clean_achievement_text(description),
                "Unlocked": unlocked,
                "Global completion": global_by_name.get(api_name),
            }
        )

    return pd.DataFrame(achievement_rows)


def show_hours_chart(chart_data, hours_column, height=350, bar_colors=("#6d8cff", "#58d8d0")):
    """Draw a playtime bar chart with game icons above the bars."""
    chart_data = chart_data.reset_index()
    hours_values = [
        round(float(hours), 1) if pd.notna(hours) else 0
        for hours in chart_data[hours_column]
    ]
    icon_markers = []
    for game_index, (_, game) in enumerate(chart_data.iterrows()):
        icon_url = game.get("icon_url", "")
        if pd.notna(icon_url) and icon_url:
            icon_url = icon_with_transparent_black_background(str(icon_url))
            icon_markers.append(
                {
                    "coord": [game_index, hours_values[game_index]],
                    "symbol": f"image://{icon_url}",
                    "symbolSize": [30, 30],
                    "symbolKeepAspect": True,
                    "symbolOffset": [0, -18],
                }
            )
    chart_options = {
        "backgroundColor": "transparent",
        "tooltip": {
            "trigger": "axis",
            "axisPointer": {"type": "shadow"},
            "backgroundColor": "#17202b",
            "borderColor": "#405060",
            "textStyle": {"color": "#f3f6fa"},
            "formatter": "{b}<br/><strong>{c}</strong> hours",
        },
        "grid": {"left": 62, "right": 24, "top": 24, "bottom": 82, "containLabel": True},
        "xAxis": {
            "type": "category",
            "data": chart_data["name"].tolist(),
            "axisTick": {"show": False},
            "axisLine": {"lineStyle": {"color": "#405060"}},
            "axisLabel": {
                "rotate": 28,
                "interval": 0,
                "hideOverlap": True,
                "color": "#aebaca",
                "fontSize": 11,
                "margin": 14,
            },
        },
        # Keep the hours scale anchored at zero and make its grid subtle.
        "yAxis": {
            "type": "value",
            "name": "Hours",
            "nameTextStyle": {"color": "#aebaca", "padding": [0, 0, 8, 0]},
            "min": 0,
            "axisLine": {"show": False},
            "axisTick": {"show": False},
            "axisLabel": {"color": "#aebaca", "formatter": "{value}"},
            "splitLine": {"lineStyle": {"color": "#2c3948", "type": "dashed"}},
        },
        "series": [
            {
                "name": "Hours played",
                "type": "bar",
                "data": hours_values,
                "barMaxWidth": 48,
                "barCategoryGap": "36%",
                "itemStyle": {
                    "borderRadius": [7, 7, 0, 0],
                    "color": {
                        "type": "linear",
                        "x": 0,
                        "y": 1,
                        "x2": 0,
                        "y2": 0,
                        "colorStops": [
                            {"offset": 0, "color": bar_colors[0]},
                            {"offset": 1, "color": bar_colors[1]},
                        ],
                    },
                },
                "emphasis": {
                    "focus": "series",
                    "itemStyle": {"shadowBlur": 12, "shadowColor": "rgba(88, 216, 208, 0.3)"},
                },
                "markPoint": {
                    "silent": True,
                    "label": {"show": False},
                    "data": icon_markers,
                },
            }
        ],
    }
    st.echarts_chart(
        chart_options,
        width="stretch",
        height=height,
        on_select="ignore",
    )


def show_playtime_share_chart(games_df, height=360):
    """Draw a pie chart for the share of total lifetime playtime."""
    played_games = games_df[games_df["playtime_hours"] > 0].sort_values(
        "playtime_hours", ascending=False
    )
    if played_games.empty:
        st.info("There is no playtime to show yet.")
        return

    top_games = played_games.head(8)
    total_playtime = float(played_games["playtime_hours"].sum())
    share_data = []
    for _, row in top_games.iterrows():
        hours = float(row["playtime_hours"])
        share_data.append(
            {
                "name": row["name"],
                "value": round(hours, 1),
                "label": {"formatter": f"{hours / total_playtime * 100:.1f}%"},
            }
        )
    other_games = played_games.iloc[8:]
    if not other_games.empty:
        other_hours = float(other_games["playtime_hours"].sum())
        share_data.append(
            {
                "name": "Other games",
                "value": round(other_hours, 1),
                "label": {"formatter": f"{other_hours / total_playtime * 100:.1f}%"},
            }
        )

    chart_options = {
        "backgroundColor": "transparent",
        "tooltip": {
            "trigger": "item",
            "backgroundColor": "#17202b",
            "borderColor": "#405060",
            "textStyle": {"color": "#f3f6fa"},
            "formatter": "{b}<br/><strong>{c}</strong> hours ({d}%)",
        },
        "legend": {
            "type": "scroll",
            "orient": "vertical",
            "right": 8,
            "top": "middle",
            "textStyle": {"color": "#aebaca", "fontSize": 12},
            "pageTextStyle": {"color": "#aebaca"},
        },
        "series": [
            {
                "name": "Lifetime playtime share",
                "type": "pie",
                "radius": ["42%", "70%"],
                "center": ["38%", "50%"],
                "data": share_data,
                "minShowLabelAngle": 8,
                "label": {
                    "show": True,
                    "position": "outside",
                    "color": "#ffffff",
                    "backgroundColor": "#0d1521",
                    "borderRadius": 4,
                    "padding": [3, 5],
                    "fontSize": 12,
                    "fontWeight": "bold",
                },
                "labelLine": {
                    "show": True,
                    "length": 14,
                    "length2": 8,
                    "lineStyle": {"color": "#8796a8"},
                },
                "itemStyle": {
                    "borderColor": "#0d1521",
                    "borderWidth": 3,
                    "borderRadius": 5,
                },
                "emphasis": {
                    "scale": True,
                    "scaleSize": 6,
                    "itemStyle": {"shadowBlur": 12, "shadowColor": "rgba(83, 212, 194, 0.25)"},
                },
            }
        ],
    }
    st.echarts_chart(
        chart_options,
        width="stretch",
        height=height,
        on_select="ignore",
    )


# ---------------------------------------------------------------------------
# Build the page. Streamlit reruns this section after clicks or new input.
# ---------------------------------------------------------------------------
st.set_page_config(page_title="My Steam Stats", page_icon="🎮", layout="wide")

st.markdown(
    """
    <style>
    /* Small layout rules that Streamlit's standard options do not expose. */
    [data-testid="stHeaderActionElements"] { display: none !important; }
    [data-testid="InputInstructions"] { display: none !important; }
    [data-testid="stImage"] button,
    [data-testid="stImageToolbar"],
    button[aria-label="View fullscreen"] { display: none !important; }
    [aria-label="Fullscreen"],
    [aria-label="View fullscreen"],
    [aria-label^="Download"],
    [title="Fullscreen"],
    [title="View fullscreen"],
    [title^="Download"] { display: none !important; }
    [data-testid="stStatusWidget"] { display: none !important; }
    [data-testid="stDeployButton"] { display: none !important; }
    .stAppDeployButton { display: none !important; }
    [data-testid="stSidebarResizeHandle"],
    .react-resizable-handle { display: none !important; pointer-events: none !important; }
    [data-testid="stSidebar"][data-collapsed="false"] {
        width: 21rem !important;
        min-width: 21rem !important;
        max-width: 21rem !important;
        box-sizing: border-box !important;
    }
    [data-testid="stAppViewContainer"] {
        background:
            radial-gradient(ellipse at 14% 0%, rgba(65, 98, 165, 0.18), transparent 38%),
            #0d1521;
        color: #e8eef5;
    }
    [data-testid="stHeader"] {
        background: transparent !important;
        box-shadow: none !important;
        border: 0 !important;
    }
    [data-testid="stSidebar"] {
        background: linear-gradient(180deg, #121d2b 0%, #0e1723 100%);
        border-right: 1px solid #253548;
    }
    [data-testid="stMainBlockContainer"] {
        padding-top: 2rem;
        padding-bottom: 3rem;
    }
    h1, h2, h3, h4 {
        color: #edf4fa;
        letter-spacing: -0.025em;
    }
    h1 { font-weight: 750; }
    [data-testid="stAppViewContainer"] p,
    [data-testid="stAppViewContainer"] label,
    [data-testid="stAppViewContainer"] li {
        color: #dce6f0;
    }
    [data-testid="stVerticalBlockBorderWrapper"] {
        background: rgba(21, 32, 46, 0.78);
        border-color: #29394c !important;
        border-radius: 16px !important;
        box-shadow: 0 10px 28px rgba(0, 0, 0, 0.14);
    }
    [data-testid="stMetric"] {
        padding: 0.75rem 0.9rem;
        border: 1px solid #29394c;
        border-radius: 12px;
        background: rgba(23, 36, 52, 0.72);
        text-align: center;
        align-items: center;
    }
    [data-testid="stMetricLabel"],
    [data-testid="stMetricValue"],
    [data-testid="stMetricDelta"] {
        display: flex;
        width: 100%;
        align-items: center;
        justify-content: center;
        text-align: center;
    }
    .st-key-steam-level-metric [data-testid="stMetric"],
    .st-key-achievement-unlocked-metric [data-testid="stMetric"] {
        max-width: 220px;
        padding: 0 !important;
        border: 0 !important;
        border-radius: 0 !important;
        background: transparent !important;
        box-shadow: none !important;
        text-align: left !important;
        align-items: flex-start !important;
    }
    .st-key-steam-level-metric [data-testid="stMetricLabel"],
    .st-key-steam-level-metric [data-testid="stMetricValue"],
    .st-key-achievement-unlocked-metric [data-testid="stMetricLabel"],
    .st-key-achievement-unlocked-metric [data-testid="stMetricValue"] {
        justify-content: flex-start !important;
        text-align: left !important;
    }
    [data-testid="stCaptionContainer"] {
        color: #a9b8c8;
    }
    [data-testid="stBaseButton-primary"] {
        background: linear-gradient(100deg, #4d68d6, #27a995);
        border: 0;
    }
    [data-testid="stBaseButton-primary"]:hover {
        filter: brightness(1.08);
        border: 0;
    }
    [data-testid="stTextInput"] input {
        border-radius: 10px;
    }
    [data-testid="stImage"] img,
    img {
        border-radius: 10px;
    }
    @media (max-width: 640px) {
        [data-testid="stSidebar"][data-collapsed="false"] {
            width: 85vw !important;
            min-width: 85vw !important;
            max-width: 85vw !important;
        }
    }
    .shiny-progress-track {
        height: 14px;
        width: 100%;
        overflow: hidden;
        border-radius: 999px;
        background: #243142;
        box-shadow: inset 0 1px 3px rgba(0, 0, 0, 0.45);
    }
    .shiny-progress-fill {
        position: relative;
        height: 100%;
        border-radius: inherit;
        background: linear-gradient(90deg, #526de0 0%, #587fe9 48%, #53d4c2 100%);
        box-shadow: 0 0 10px rgba(83, 212, 194, 0.35);
        overflow: hidden;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

# ---------------------------------------------------------------------------
# Sidebar inputs and Steam library loading
# ---------------------------------------------------------------------------
st.title("My Steam Stats")

st.sidebar.header("Connect to Steam")
api_key = st.sidebar.text_input("Steam Web API key", type="password")
steam_id = st.sidebar.text_input("SteamID64")
load_games = st.sidebar.button("Load my games", type="primary")
if load_games:
    if not api_key or not steam_id:
        st.error("Please enter both your API key and SteamID64 in the sidebar.")
    else:
        with st.spinner("Loading your Steam library..."):
            try:
                # First request: count games Steam says the user owns.
                response = requests.get(
                    STEAM_OWNED_GAMES_URL,
                    params={
                        "key": api_key,
                        "steamid": steam_id,
                        "include_appinfo": "true",
                        "include_played_free_games": "false",
                    },
                    timeout=20,
                )
                response.raise_for_status()
                owned_games = response.json().get("response", {}).get("games", [])
    
                # Second request includes free games the user has played.
                all_games_response = requests.get(
                    STEAM_OWNED_GAMES_URL,
                    params={
                        "key": api_key,
                        "steamid": steam_id,
                        "include_appinfo": "true",
                        "include_played_free_games": "true",
                    },
                    timeout=20,
                )
                all_games_response.raise_for_status()
                all_games = all_games_response.json().get("response", {}).get("games", [])
                # Steam sometimes omits rtime_last_played when game details are requested.
                # Ask for the smaller playtime-only response and merge its timestamps by app ID.
                last_played_by_app = {}
                if any(not game.get("rtime_last_played") for game in all_games):
                    # The simpler response can include timestamps missing from
                    # the detailed response. Match games by their numeric app ID.
                    try:
                        playtime_response = requests.get(
                            STEAM_OWNED_GAMES_URL,
                            params={
                                "key": api_key,
                                "steamid": steam_id,
                                "include_appinfo": "false",
                                "include_played_free_games": "true",
                            },
                            timeout=20,
                        )
                        playtime_response.raise_for_status()
                        playtime_games = playtime_response.json().get("response", {}).get("games", [])
                        for game in playtime_games:
                            timestamp = game.get("rtime_last_played")
                            if timestamp:
                                last_played_by_app[int(game["appid"])] = timestamp
                    except (requests.exceptions.RequestException, ValueError, TypeError):
                        pass
    
                    # This endpoint is limited to recently played games, but can fill
                    # timestamps that are missing from the full library response.
                    try:
                        recent_response = requests.get(
                            STEAM_RECENT_GAMES_URL,
                            params={"key": api_key, "steamid": steam_id, "count": 0},
                            timeout=20,
                        )
                        recent_response.raise_for_status()
                        recent_api_games = recent_response.json().get("response", {}).get("games", [])
                        for game in recent_api_games:
                            timestamp = game.get("rtime_last_played")
                            if timestamp:
                                last_played_by_app[int(game["appid"])] = timestamp
                    except (requests.exceptions.RequestException, ValueError, TypeError):
                        pass
    
                # Fill any remaining gaps with timestamps from the recent list.
                for game in all_games:
                    if not game.get("rtime_last_played"):
                        game["rtime_last_played"] = last_played_by_app.get(int(game["appid"]), 0)
                owned_app_ids = {int(game["appid"]) for game in owned_games}
    
                if not all_games:
                    st.session_state.pop("games_df", None)
                    st.warning(
                        "Steam returned no games. Check that the SteamID64 is correct "
                        "and that your Steam Game Details privacy setting allows this data."
                    )
                else:
                    # Steam sends minutes. Add easier-to-use hour columns once.
                    games_df = pd.DataFrame(all_games)
                    games_df["playtime_hours"] = games_df["playtime_forever"].fillna(0) / 60
                    recent_minutes = games_df.get(
                        "playtime_2weeks", pd.Series(0, index=games_df.index)
                    ).fillna(0)
                    games_df["recent_hours"] = recent_minutes / 60
                    if "rtime_last_played" not in games_df:
                        games_df["rtime_last_played"] = 0
                    games_df["name"] = games_df["name"].fillna("Unknown game")
                    games_df["icon_url"] = games_df.apply(game_icon_url, axis=1)
                    games_df = games_df.sort_values("playtime_hours", ascending=False)
                    # session_state keeps data available when Streamlit reruns
                    # this file after a click or dropdown selection.
                    st.session_state["games_df"] = games_df
                    st.session_state["achievement_cache"] = {}
                    st.session_state["games_owned_count"] = len(owned_app_ids)
                    st.session_state["profile_data"] = load_profile_data(api_key, steam_id)
    
            except requests.exceptions.HTTPError:
                # Do not show the raw URL here: Steam's API key is part of the URL.
                st.error("Steam returned an error. Check your API key and SteamID64, then try again.")
            except requests.exceptions.RequestException:
                st.error("Could not reach Steam right now. Check your internet connection and try again.")
            except (ValueError, KeyError):
                st.error("Steam returned data this app did not expect. Please try again later.")

# ---------------------------------------------------------------------------
# Dashboard display. These blocks run after a library has been loaded.
# ---------------------------------------------------------------------------
if "games_df" in st.session_state:
    games_df = st.session_state["games_df"]

    profile_data = st.session_state.get("profile_data")
    if not profile_data and api_key and steam_id:
        with st.spinner("Loading your Steam profile..."):
            profile_data = load_profile_data(api_key, steam_id)
            st.session_state["profile_data"] = profile_data
    profile_data = profile_data or {}
    profile = profile_data.get("profile") or {}

    total_hours = games_df["playtime_hours"].sum()
    played_games_count = int((games_df["playtime_hours"] > 0).sum())
    never_played = int((games_df["playtime_hours"] == 0).sum())
    recently_played = int((games_df["recent_hours"] > 0).sum())
    # Profile details, level progress, library counts, badges, and friends.
    with st.container(border=True):
        if st.button("Refresh profile details", key="refresh_profile_details"):
            with st.spinner("Refreshing profile, badges, and friends..."):
                profile_data = load_profile_data(api_key, steam_id)
                st.session_state["profile_data"] = profile_data
                profile = profile_data.get("profile") or {}

        identity, level_column = st.columns([4, 1])
        with identity:
            avatar, identity_text = st.columns([1, 6])
            with avatar:
                if profile.get("avatarfull"):
                    show_static_image(profile["avatarfull"], width_px=128)
            with identity_text:
                st.markdown(f"### {profile.get('personaname', 'Steam profile')}")
                if profile.get("profileurl"):
                    st.markdown(f"[Open Steam profile]({profile['profileurl']})")
                if profile.get("personastate") is not None:
                    state_label = "Online" if profile.get("personastate") else "Offline"
                    st.caption(state_label)
        with level_column:
            with st.container(key="steam-level-metric"):
                if profile_data.get("level") is not None:
                    st.metric("Steam level", profile_data["level"])
                else:
                    st.metric("Steam level", "N/A")

        xp = profile_data.get("xp", {})
        if xp:
            level_xp = max(int(xp.get("total", 0)) - int(xp.get("current_level_start", 0)), 0)
            xp_to_next = max(int(xp.get("to_next_level", 0)), 0)
            level_xp_total = level_xp + xp_to_next
            if level_xp_total:
                show_shiny_progress(level_xp / level_xp_total, "Steam level XP")
                st.caption(
                    f"{level_xp:,} XP earned this level; "
                    f"{xp_to_next:,} XP to the next level"
                )

        st.divider()
        first, second, third, fourth, fifth = st.columns(5)
        first.metric("Games bought", st.session_state.get("games_owned_count", len(games_df)))
        second.metric("Total playtime", format_hours(total_hours).replace(" hours", " h"))
        third.metric("Games played", played_games_count)
        fourth.metric("Games with no playtime", never_played)
        fifth.metric("Games played recently", recently_played)

        st.divider()
        badge_column, friends_column = st.columns([1, 1.6], gap="large")
        with badge_column:
            badges = profile_data.get("badges", [])
            st.markdown(f"#### Badges ({len(badges)})")
            if badges:
                app_names = {
                    int(row["appid"]): row["name"]
                    for _, row in games_df.dropna(subset=["appid"]).iterrows()
                }
                app_icons = {
                    int(row["appid"]): row["icon_url"]
                    for _, row in games_df.dropna(subset=["appid"]).iterrows()
                }
                badge_rows = []
                for badge in badges:
                    app_id = badge.get("appid")
                    game_name = app_names.get(int(app_id), "Game badge") if app_id else None
                    badge_name = badge.get("display_name") or game_name or "Community badge"
                    badge_icon = badge.get("icon_url") or (
                        app_icons.get(int(app_id), "") if app_id else ""
                    )
                    if not badge_icon:
                        badge_icon = placeholder_icon("S", "#386b9c")
                    badge_rows.append(
                        {
                            "Icon": badge_icon,
                            "Badge": badge_name,
                            "Level": badge.get("level", 1),
                            "XP": badge.get("xp", 0),
                        }
                    )
                st.markdown(
                    fixed_table_html(
                        pd.DataFrame(badge_rows),
                        column_widths=[14, 56, 15, 15],
                        image_columns={"Icon"},
                    ),
                    unsafe_allow_html=True,
                )
            elif profile_data.get("errors", {}).get("badges"):
                st.caption(profile_data["errors"]["badges"])
            else:
                st.caption("No badges were returned.")

        with friends_column:
            friends = profile_data.get("friends", [])
            friend_count = profile_data.get("friend_count", len(friends))
            st.markdown(f"#### Friends ({friend_count})")
            if friends:
                friend_columns = st.columns(4, gap="large")
                for index, friend in enumerate(friends):
                    with friend_columns[index % len(friend_columns)]:
                        if friend.get("avatarfull"):
                            show_static_image(friend["avatarfull"], width_px=48)
                        friend_name = str(friend.get("personaname", "Steam friend"))
                        st.markdown(
                            '<div title="'
                            + html_escape(friend_name, quote=True)
                            + '" style="white-space:nowrap;overflow:hidden;'
                            'text-overflow:ellipsis;width:100%;">'
                            + html_escape(friend_name)
                            + "</div>",
                            unsafe_allow_html=True,
                        )
                        st.markdown('<div style="height:14px"></div>', unsafe_allow_html=True)
            elif profile_data.get("errors", {}).get("friends"):
                st.caption(profile_data["errors"]["friends"])
            else:
                st.caption("No public friends were returned.")

    # Charts use the library table prepared above.
    st.subheader("Most-played games")
    chart_game_limit = 10
    top_games = games_df.head(chart_game_limit).set_index("name")
    show_hours_chart(
        top_games,
        "playtime_hours",
        height=430,
        bar_colors=("#526bd8", "#8ea5ff"),
    )

    # This pie chart groups games outside the top eight into "Other games".
    st.subheader("Lifetime playtime share")
    show_playtime_share_chart(games_df)

    st.subheader("Most-played in the last two weeks")
    recent_games = games_df[games_df["recent_hours"] > 0].sort_values(
        "recent_hours", ascending=False
    )
    if recent_games.empty:
        st.info("No recent playtime was returned for these games.")
    else:
        recent_chart = recent_games.head(chart_game_limit).set_index("name")
        show_hours_chart(
            recent_chart,
            "recent_hours",
            bar_colors=("#258f84", "#70e1c4"),
        )

    # Search filters the game cards without making another Steam request.
    st.subheader("Find a game")
    search = st.text_input("Search games by name")
    visible_games = games_df[
        [
            "appid",
            "icon_url",
            "name",
            "playtime_hours",
            "recent_hours",
            "rtime_last_played",
        ]
    ]
    if search:
        visible_games = visible_games[
            visible_games["name"].str.contains(search, case=False, na=False)
        ]
    # Reuse cached achievement details on each rerun, so cards do not request
    # the same game data repeatedly.
    achievement_cache = st.session_state.get("achievement_cache", {})
    card_columns = st.columns(3)
    for card_index, (_, game) in enumerate(visible_games.iterrows()):
        with card_columns[card_index % len(card_columns)]:
            with st.container(border=True):
                cover = game_cover_url(game.get("appid")) or game.get("icon_url", "")
                if cover:
                    show_static_image(cover)
                st.markdown(f"**{game['name']}**")
                st.caption(f"Total playtime: {format_hours(game['playtime_hours'])}")
                st.caption(
                    "Last played: "
                    + format_last_played(
                        game.get("rtime_last_played", 0), game["playtime_hours"]
                    )
                )
                recent_hours = game["recent_hours"]
                if pd.isna(recent_hours):
                    recent_hours = 0.0
                st.caption(f"Last two weeks: {format_hours(recent_hours)}")

                app_id = game.get("appid")
                if pd.notna(app_id) and int(app_id) in achievement_cache:
                    game_achievements = achievement_cache[int(app_id)]
                    if game_achievements.empty:
                        st.caption("No achievement list available")
                    else:
                        unlocked = int(game_achievements["Unlocked"].sum())
                        total = len(game_achievements)
                        show_shiny_progress(unlocked / total, "Achievements completed")
                        st.caption(f"Achievements: {unlocked} of {total}")
    # Achievement details load only for the game selected in this dropdown.
    st.subheader("Achievements by game")
    games_with_ids = games_df.dropna(subset=["appid"]).copy()
    games_with_ids["appid"] = games_with_ids["appid"].astype(int)
    game_names = {
        int(row["appid"]): row["name"] for _, row in games_with_ids.iterrows()
    }
    if not game_names:
        st.info("No game IDs are available for achievements.")
    else:
        achievement_cache = st.session_state.setdefault("achievement_cache", {})
        achievement_errors = st.session_state.setdefault("achievement_errors", {})
        selected_app_id = st.selectbox(
            "Choose a game",
            list(game_names),
            format_func=lambda app_id: game_names[app_id],
            key="achievement_game_choice",
        )
        if achievement_errors.get(selected_app_id) == "Your achievement progress returned HTTP 400.":
            achievement_errors[selected_app_id] = "This game has no achievements."
        # Only make achievement API calls for the game currently selected.
        if selected_app_id not in achievement_cache and selected_app_id not in achievement_errors:
            try:
                achievements_df = load_game_achievements(
                    api_key, steam_id, selected_app_id
                )
                achievement_cache[selected_app_id] = achievements_df
                st.rerun()
            except requests.exceptions.Timeout:
                achievement_errors[selected_app_id] = (
                    "Steam took too long to reply. Please try again."
                )
            except requests.exceptions.RequestException:
                achievement_errors[selected_app_id] = (
                    "Could not reach Steam. Check your internet connection and try again."
                )
            except SteamAchievementError as error:
                if isinstance(error, SteamAchievementHTTPError) and error.status == 403:
                    if error.endpoint == "Your achievement progress":
                        achievement_errors[selected_app_id] = (
                            "Steam blocked the request for your achievement progress (HTTP 403). "
                            "This can happen when your Steam profile or game details are private, "
                            "or when Steam temporarily blocks requests. Check your profile privacy "
                            "settings, then try again later."
                        )
                    else:
                        achievement_errors[selected_app_id] = (
                            "Steam blocked the request for this game's achievement list (HTTP 403). "
                            "The game may not expose achievement data, or Steam may be temporarily "
                            "blocking requests. Try another game and check again later."
                        )
                elif isinstance(error, SteamAchievementHTTPError):
                    achievement_errors[selected_app_id] = (
                        f"Steam returned HTTP {error.status} for {error.endpoint.lower()}. "
                        "Please try again later."
                    )
                else:
                    achievement_errors[selected_app_id] = str(error)
            except (ValueError, KeyError, TypeError):
                achievement_errors[selected_app_id] = (
                    "Steam sent achievement data in a format the dashboard did not expect. "
                    "Try another game."
                )

        if selected_app_id in achievement_errors:
            error_message = achievement_errors[selected_app_id]
            if error_message == "This game has no achievements.":
                st.info(error_message)
            else:
                st.error(error_message)
                if st.button("Try loading again", key="retry_selected_achievements"):
                    del achievement_errors[selected_app_id]
                    st.rerun()

        if selected_app_id in achievement_cache:
            achievements_df = achievement_cache[selected_app_id]
            if achievements_df.empty:
                st.info("Steam has no achievement data available for this game.")
            else:
                achievements_df = achievements_df.assign(
                    _global_sort=pd.to_numeric(
                        achievements_df["Global completion"], errors="coerce"
                    )
                ).sort_values(
                    ["_global_sort", "Achievement"],
                    ascending=[False, True],
                    na_position="last",
                    kind="stable",
                ).drop(columns="_global_sort").reset_index(drop=True)
                unlocked_count = int(achievements_df["Unlocked"].sum())
                total_count = len(achievements_df)
                with st.container(key="achievement-unlocked-metric"):
                    st.metric("Achievements unlocked", f"{unlocked_count} of {total_count}")
                show_shiny_progress(unlocked_count / total_count, "Achievements completed")
                display_achievements = achievements_df.copy()
                display_achievements["Unlocked"] = display_achievements["Unlocked"].map(
                    {True: "\u2705", False: "\u274c"}
                )
                display_achievements["Global completion"] = display_achievements[
                    "Global completion"
                ].map(format_global_completion)
                st.markdown(
                    fixed_table_html(
                        display_achievements,
                        column_widths=[7, 21, 47, 10, 15],
                        image_columns={"Icon"},
                    ),
                    unsafe_allow_html=True,
                )
else:
    st.info("Enter your Steam API key and SteamID64.")

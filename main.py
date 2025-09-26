import base64
import os
import webbrowser
from time import sleep, monotonic

import flet as ft
import folium
import httpx
from geopy.distance import geodesic
from geopy.exc import GeocoderTimedOut, GeocoderServiceError
from geopy.geocoders import Nominatim
from geopy.geocoders import Photon, ArcGIS

NOMINATIM_DOMAINS = [
    "nominatim.openstreetmap.org",   # официальный
    "geocode.maps.co",               # публичный Nominatim-совместимый
    "nominatim.openstreetmap.fr"     # зеркало от osm.fr
]

def get_geolocators(user_agent: str = "osm-navigator-flet-app"):
    """Создает список геолокаторов. Быстрые провайдеры — первыми."""
    geos = []
    # 1) Photon (обычно быстрый)
    try:
        geos.append(Photon(user_agent=user_agent, scheme="https"))
    except Exception:
        pass
    # 2) ArcGIS
    try:
        geos.append(ArcGIS(timeout=5))
    except Exception:
        pass
    # 3) Nominatim-совместимые домены — резерв
    for domain in ["geocode.maps.co", "nominatim.openstreetmap.fr", "nominatim.openstreetmap.org"]:
        try:
            geos.append(Nominatim(user_agent=user_agent, scheme="https", domain=domain))
        except Exception:
            continue
    return geos

# Словарь для перевода часто используемых слов
TRANSLATIONS = {
    "Екатеринбург": "Yekaterinburg",
    "УрФУ": "Ural Federal University",
    "Мира": "Mira",
    "Гагарина": "Gagarina",
    "ул.": "ul.",
    "улица": "street",
    "Россия": "Russia"
}

def translate_address(addr):
    """Простой перевод адреса на английский"""
    for ru, en in TRANSLATIONS.items():
        addr = addr.replace(ru, en)
    return addr

def normalize_address(address: str) -> str:
    """Нормализует адрес: убирает лишние пробелы, добавляет страну по умолчанию."""
    addr = (address or "").strip()
    # Нормализуем некоторые символы
    addr = addr.replace("Ё", "Е").replace("ё", "е")
    # Если нет страны, добавим Россия — это помогает Nominatim
    lowered = addr.lower()
    if "россия" not in lowered and "russia" not in lowered and "ru" not in lowered:
        if addr:
            addr = f"{addr}, Россия"
    return addr


def safe_geocode(address, max_retries=3, timeout=10, max_total_seconds=None, quick=False):
    """Безопасный геокодинг: ретраи, несколько вариантов строки, переключение доменов."""
    address_norm = normalize_address(address)
    address_en = translate_address(address)
    address_en_norm = translate_address(address_norm)
    queries = [address, address_norm, address_en, address_en_norm]
    # В быстром режиме ограничим число доменов и урежем список запросов
    if quick:
        queries = [address_norm, address_en_norm]

    geolocators = get_geolocators()
    if quick and len(geolocators) > 2:
        geolocators = geolocators[:2]
    last_error = None
    start_ts = monotonic()

    cache: dict[str, object] = {}

    for attempt in range(max_retries):
        for geo in geolocators:
            for q in queries:
                if not q:
                    continue
                # Кэш по строке запроса
                if q in cache:
                    return cache[q]
                try:
                    # У разных провайдеров разные параметры — подберем безопасный вызов
                    kwargs = {"timeout": timeout, "exactly_one": True}
                    # Только провайдеры Nominatim/Photon понимают language и addressdetails
                    if isinstance(geo, (Nominatim, Photon)):
                        kwargs.update({
                            "language": "ru"
                        })
                    if isinstance(geo, Nominatim):
                        kwargs.update({
                            "country_codes": "ru",
                            "addressdetails": True
                        })

                    location = geo.geocode(q, **kwargs)
                    if location:
                        cache[q] = location
                        return location
                    # Второй проход без ограничения страны
                    kwargs2 = {"timeout": timeout, "exactly_one": True}
                    if isinstance(geo, (Nominatim, Photon)):
                        kwargs2.update({"language": "ru"})
                    location = geo.geocode(q, **kwargs2)
                    if location:
                        cache[q] = location
                        return location
                except (GeocoderTimedOut, GeocoderServiceError) as ex:
                    last_error = ex
                    # Переходим к следующему домену/запросу
                    continue
                except Exception as ex:
                    last_error = ex
                    continue
                finally:
                    if max_total_seconds is not None and (monotonic() - start_ts) >= max_total_seconds:
                        # Превышен общий лимит времени
                        if last_error is None:
                            last_error = TimeoutError("Превышен лимит времени поиска адреса")
                        raise RuntimeError(
                            f"Не удалось найти адрес '{address}' за отведённое время: {last_error}"
                        )
        # Небольшая пауза и новая попытка полного цикла
        sleep(0.8 if quick else 1.5)

    if last_error:
        raise RuntimeError(
            f"Не удалось найти адрес '{address}' после {max_retries} попыток: {last_error}"
        )
    return None

def main(page: ft.Page):
    page.title = "🧭 OSM Навигатор"
    page.window.width = 900
    page.window.height = 700
    page.padding = 20
    page.theme_mode = ft.ThemeMode.LIGHT

    profile_dd = ft.Dropdown(
        label="Профиль",
        width=200,
        options=[
            ft.dropdown.Option("walking", "Пешком"),
            ft.dropdown.Option("cycling", "Велосипед"),
            ft.dropdown.Option("driving", "Авто"),
        ],
        value="walking"
    )

    start_field = ft.TextField(
        label="Откуда (адрес)",
        hint_text="Например: Екатеринбург, Гагарина 47",
        width=400,
        on_submit=lambda e: check_address(e.control.value, "start")
    )
    end_field = ft.TextField(
        label="Куда (адрес)",
        hint_text="Например: УрФУ, Мира 19",
        width=400,
        on_submit=lambda e: check_address(e.control.value, "end")
    )
    status_text = ft.Text("", size=14)
    map_path = None
    current_center = [0.0, 0.0]
    current_zoom = 13
    current_route_points = None
    current_start = None
    current_end = None

    # Не используем WebView на этой платформе — сразу работаем со статичной картой
    webview = None

    # Статичная картинка карты (на случай, если WebView недоступен)
    map_image = ft.Image(src=None, visible=False, width=860, height=520, fit=ft.ImageFit.CONTAIN)

    def pan_delta_for_zoom(zoom: int) -> float:
        # Чем больше зум, тем меньше шаг панорамирования
        zoom = max(3, min(18, int(zoom)))
        return 0.5 / (2 ** (zoom - 10))  # эмпирически

    def update_static_map():
        if current_start and current_end:
            last_err = None
            for base in STATIC_MAP_BASES:
                try:
                    img_url = build_static_map_url(
                        center=current_center,
                        start=current_start,
                        end=current_end,
                        poly_points=current_route_points,
                        zoom=current_zoom,
                        size=(860, 520),
                        base=base
                    )
                    with httpx.Client(timeout=10.0) as client:
                        resp = client.get(img_url)
                        resp.raise_for_status()
                        if "image" not in resp.headers.get("content-type", ""):
                            raise RuntimeError("Static map response is not an image")
                        map_image.src = None
                        map_image.src_base64 = base64.b64encode(resp.content).decode("ascii")
                        map_image.visible = True
                        page.update()
                        return
                except Exception as ex:
                    last_err = ex
                    continue
            # Если не удалось загрузить ни с одного зеркала
            map_image.visible = False
            page.update()

    def on_zoom_in(e=None):
        nonlocal current_zoom
        current_zoom = min(18, current_zoom + 1)
        update_static_map()

    def on_zoom_out(e=None):
        nonlocal current_zoom
        current_zoom = max(3, current_zoom - 1)
        update_static_map()

    def on_pan(dx: float, dy: float):
        # dy: положительное — вверх по широте
        step = pan_delta_for_zoom(current_zoom)
        current_center[0] += dy * step
        current_center[1] += dx * step
        update_static_map()

    controls_row = ft.Row([
        ft.IconButton(ft.icons.REMOVE, tooltip="Отдалить", on_click=on_zoom_out),
        ft.IconButton(ft.icons.ADD, tooltip="Приблизить", on_click=on_zoom_in),
        ft.IconButton(ft.icons.ARROW_UPWARD, tooltip="Вверх", on_click=lambda e: on_pan(0, +1)),
        ft.IconButton(ft.icons.ARROW_DOWNWARD, tooltip="Вниз", on_click=lambda e: on_pan(0, -1)),
        ft.IconButton(ft.icons.ARROW_BACK, tooltip="Влево", on_click=lambda e: on_pan(-1, 0)),
        ft.IconButton(ft.icons.ARROW_FORWARD, tooltip="Вправо", on_click=lambda e: on_pan(+1, 0)),
    ], alignment=ft.MainAxisAlignment.CENTER)

    def open_map_in_browser(e=None):
        if map_path and os.path.exists(map_path):
            webbrowser.open('file://' + map_path)

    STATIC_MAP_BASES = [
        "https://staticmap.openstreetmap.de/staticmap.php",
        "https://staticmap.rrze.fau.de/staticmap.php"
    ]

    def build_static_map_url(center, start, end, poly_points=None, zoom=13, size=(860, 520), base="https://staticmap.openstreetmap.de/staticmap.php"):
        # base: static OSM services
        width, height = size
        clat, clon = center
        # markers: lat,lon,color — статичный сервис ожидает запятые/черты необязательно закодированные
        markers = f"{start[0]:.6f},{start[1]:.6f},lightblue1|{end[0]:.6f},{end[1]:.6f},red"
        # path supports: weight:5|color:blue|lat,lon|lat,lon|...
        path_parts = ["weight:5", "color:blue"]
        if poly_points and len(poly_points) > 1:
            # Сэмплинг чтобы не превысить длину URL
            step = max(1, int(len(poly_points) / 120))
            for lat, lon in poly_points[::step]:
                path_parts.append(f"{lat:.6f},{lon:.6f}")
        else:
            path_parts.append(f"{start[0]:.6f},{start[1]:.6f}")
            path_parts.append(f"{end[0]:.6f},{end[1]:.6f}")
        path_str = "|".join(path_parts)
        # Формируем строку параметров вручную, оставляя запятые и | как есть
        qs = (
            f"center={clat:.6f},{clon:.6f}"
            f"&zoom={zoom}"
            f"&size={width}x{height}"
            f"&markers={markers}"
            f"&path={path_str}"
        )
        return base + "?" + qs

    def check_address(addr, field_name):
        """Проверяет, можно ли найти адрес"""
        if not addr.strip():
            return
        try:
            # Попробуем найти адрес
            # Быстрая проверка по Enter, ограничиваем общее время
            location = safe_geocode(addr, max_retries=1, timeout=5, max_total_seconds=5, quick=True)
            if location:
                if field_name == "start":
                    start_status.value = "✅ Адрес найден"
                    start_status.color = ft.colors.GREEN
                else:
                    end_status.value = "✅ Адрес найден"
                    end_status.color = ft.colors.GREEN
            else:
                if field_name == "start":
                    start_status.value = "❌ Не найден"
                    start_status.color = ft.colors.RED
                else:
                    end_status.value = "❌ Не найден"
                    end_status.color = ft.colors.RED
        except Exception as ex:
            if field_name == "start":
                start_status.value = "⚠️ Ошибка"
                start_status.color = ft.colors.ORANGE
            else:
                end_status.value = "⚠️ Ошибка"
                end_status.color = ft.colors.ORANGE
        page.update()

    start_status = ft.Text("", size=12)
    end_status = ft.Text("", size=12)

    def build_route(e):
        nonlocal map_path
        start_addr = start_field.value.strip()
        end_addr = end_field.value.strip()
        profile = profile_dd.value or "walking"

        if not start_addr or not end_addr:
            status_text.value = "⚠️ Заполните оба адреса"
            status_text.color = ft.colors.RED
            page.update()
            return

        status_text.value = "🔍 Ищем адреса на карте..."
        status_text.color = ft.colors.BLUE
        page.update()

        try:
            # Попробуем найти адреса
            # Основной поиск — нормальный режим, но ограничим общее время, чтобы UI не "вис".
            start_loc = safe_geocode(start_addr, max_retries=2, timeout=8, max_total_seconds=12)
            end_loc = safe_geocode(end_addr, max_retries=2, timeout=8, max_total_seconds=12)

            if not start_loc:
                status_text.value = f"❌ Не удалось найти адрес: {start_addr}"
                status_text.color = ft.colors.RED
                page.update()
                return

            if not end_loc:
                status_text.value = f"❌ Не удалось найти адрес: {end_addr}"
                status_text.color = ft.colors.RED
                page.update()
                return

            start = [start_loc.latitude, start_loc.longitude]
            end = [end_loc.latitude, end_loc.longitude]

            # Центр карты
            center = [(start[0] + end[0]) / 2, (start[1] + end[1]) / 2]
            m = folium.Map(location=center, zoom_start=12)

            # Маркеры
            folium.Marker(
                start,
                popup=f"Старт: {start_addr}",
                icon=folium.Icon(color="green", icon="play")
            ).add_to(m)
            folium.Marker(
                end,
                popup=f"Финиш: {end_addr}",
                icon=folium.Icon(color="red", icon="flag")
            ).add_to(m)

            # Попытка построить маршрут по дорогам через OSRM
            routed = False
            route_distance_km = None
            route_duration_min = None
            route_points = None  # список [lat, lon] для статичной карты
            try:
                base = "https://router.project-osrm.org/route/v1"
                # OSRM ожидает lon,lat
                coords = f"{start[1]},{start[0]};{end[1]},{end[0]}"
                url = f"{base}/{profile}/{coords}?overview=full&geometries=geojson&alternatives=false&steps=false"
                with httpx.Client(timeout=12.0) as client:
                    resp = client.get(url)
                    resp.raise_for_status()
                    data = resp.json()
                if data.get("code") == "Ok" and data.get("routes"):
                    r0 = data["routes"][0]
                    geometry = r0["geometry"]["coordinates"]  # [[lon,lat], ...]
                    latlngs = [[lat, lon] for lon, lat in geometry]
                    folium.PolyLine(latlngs, color="blue", weight=5, opacity=0.9).add_to(m)
                    routed = True
                    route_distance_km = (r0.get("distance", 0.0) or 0.0) / 1000.0
                    route_duration_min = (r0.get("duration", 0.0) or 0.0) / 60.0
                    route_points = latlngs
            except Exception:
                routed = False

            if not routed:
                # Фолбэк — прямая линия, если OSRM недоступен
                folium.PolyLine([start, end], color="blue", weight=4, opacity=0.8, dash_array="5, 7").add_to(m)

            # Расстояние/время
            if route_distance_km is not None:
                info_html = f"{route_distance_km:.1f} км • {route_duration_min:.0f} мин"
            else:
                dist_km = geodesic(start, end).kilometers
                info_html = f"~{dist_km:.1f} км по прямой"
            folium.map.Marker(
                [center[0] + 0.005, center[1]],
                icon=folium.DivIcon(
                    html=f'<div style="font-size: 14pt; font-weight: bold; color: #2c3e50;">{info_html}</div>'
                )
            ).add_to(m)

            # Сохраняем карту
            map_path = os.path.abspath("route.html")
            m.save(map_path)

            status_text.value = "✅ Маршрут построен!"
            status_text.color = ft.colors.GREEN
            page.update()

            # Показываем карту в приложении: WebView или статичная картинка
            # Обновляем состояние для статической карты
            current_center[0], current_center[1] = center[0], center[1]
            current_zoom = 13
            current_route_points = route_points
            current_start = start
            current_end = end

            # На этой платформе показываем статичную карту
            update_static_map()

        except Exception as ex:
            # Более дружелюбное сообщение
            msg = str(ex)
            if "timed out" in msg.lower() or "timeout" in msg.lower():
                status_text.value = (
                    "❌ Сетевая ошибка при геокодировании. Проверьте интернет/прокси/фаервол. "
                    "Попробуйте снова или смените провайдера."
                )
            else:
                status_text.value = f"❌ Ошибка: {msg}"
            status_text.color = ft.colors.RED
            page.update()

    build_btn = ft.ElevatedButton(
        "Построить маршрут 🗺️",
        icon=ft.icons.DIRECTIONS,
        on_click=build_route,
        width=220,
        height=50
    )

    page.add(
        ft.Column([
            ft.Text("🧭 OSM Навигатор", size=30, weight="bold", text_align=ft.TextAlign.CENTER),
            ft.Text("Маршрут по дорогам (OSRM) между двумя адресами", size=14, text_align=ft.TextAlign.CENTER),
            ft.Divider(height=30),
            ft.Row([
                ft.Column([
                    start_field,
                    start_status
                ], spacing=5),
                ft.Column([
                    end_field,
                    end_status
                ], spacing=5),
                profile_dd
            ], alignment=ft.MainAxisAlignment.CENTER),
            ft.Row([
                build_btn,
                ft.TextButton("Открыть карту в браузере", on_click=open_map_in_browser)
            ], alignment=ft.MainAxisAlignment.CENTER),
            ft.Divider(height=20),
            status_text,
            webview if webview is not None else ft.Container(),
            map_image,
            controls_row,
            ft.Divider(height=10),
            ft.Text("ℹ️ Данные берутся из OpenStreetMap. Не делайте запросы слишком часто.", size=12, color=ft.colors.GREY_600)
        ], alignment=ft.MainAxisAlignment.START, horizontal_alignment=ft.CrossAxisAlignment.CENTER)
    )

ft.app(target=main)
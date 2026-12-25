import ctypes
import sys
import os
import json
import traceback
import urllib.request

# Проверяем наличие необходимых библиотек для работы с окнами Windows
try:
    import win32gui
    import win32con
except ImportError:
    print("ERROR: pywin32 is required. Install it via: pip install pywin32")
    input("Press Enter to exit...")
    sys.exit(1)

LOG_PATH = os.path.join(os.path.dirname(sys.executable), "esp_log.txt")

def log(msg):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(str(msg) + "\n")
    except Exception:
        pass
    print(msg, flush=True)

log("=== START ===")

try:
    import pymem
    import pymem.process
    log("pymem imported OK")
except Exception as e:
    log("pymem import FAILED: " + str(e))
    log(traceback.format_exc())
    input("Press Enter to exit...")
    sys.exit(1)

try:
    import pygame
    log("pygame imported OK")
except Exception as e:
    log("pygame import FAILED: " + str(e))
    log(traceback.format_exc())
    input("Press Enter to exit...")
    sys.exit(1)

PROCESS_NAME = "cs2.exe"
MODULE_NAME = "client.dll"
OFFSETS_URL = "https://raw.githubusercontent.com/a2x/cs2-dumper/main/output/offsets.json"
SCHEMAS_URL = "https://raw.githubusercontent.com/a2x/cs2-dumper/main/output/client_dll.json"

FALLBACK_OFFSETS = {
    "dwEntityList": 0x2714590,
    "dwLocalPlayerPawn": 0x255EAB8,
    "dwViewMatrix": 0x25643D0,
}

ENTITY_STRIDE = 0x70  # Актуальный stride для CS2 (обновлен с 0x78)
CHUNK_STRIDE = 0x78

ENT = {
    "m_iHealth": 0x34C,
    "m_iTeamNum": 0x3E7,
    "m_lifeState": 0x354,
    "m_pGameSceneNode": 0x330,
    "m_vecAbsOrigin": 0xD0,        # Фоллбэк, если не найден в схеме
    "m_vecAbsOrigin_scene": 0xC8,  # Актуальное смещение в CGameSceneNode
    "m_iIDEntIndex": 0x370C,
}

SCENE = {
    "m_modelState": 0x140,
    "m_boneArrayOffset": 0x80,
    "boneStride": 32,
    "maxBones": 32,
}

BONE_PAIRS = [
    (0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 6), (6, 7),
    (4, 8), (8, 9), (9, 10), (10, 11),
    (4, 12), (12, 13), (13, 14), (14, 15),
    (0, 17), (17, 18), (18, 19),
    (0, 20), (20, 21), (21, 22),
]

SCREEN_WIDTH = 1920
SCREEN_HEIGHT = 1080
COLOR_ENEMY = (0, 255, 0)
COLOR_TEAM = (255, 0, 0)
LINE_WIDTH = 2


def fetch_json(url):
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        log("fetch failed " + url + ": " + str(e))
        return None


def resolve_offsets():
    offsets = dict(FALLBACK_OFFSETS)
    data = fetch_json(OFFSETS_URL)
    if data and "client.dll" in data:
        c = data["client.dll"]
        for k in ("dwLocalPlayerPawn", "dwViewMatrix"):
            if k in c:
                offsets[k] = c[k]
        log("offsets after update: " + str(offsets))
    else:
        log("using fallback offsets: " + str(offsets))

    schemas = fetch_json(SCHEMAS_URL)
    if schemas:
        try:
            # Обновляем поля из C_BaseEntity
            ent = schemas["client.dll"]["classes"]["C_BaseEntity"]["fields"]
            for k in ("m_iHealth", "m_iTeamNum", "m_lifeState", "m_pGameSceneNode"):
                if k in ent:
                    ENT[k] = ent[k]
            
            # m_vecAbsOrigin находится в CGameSceneNode, а не в C_BaseEntity
            if "CGameSceneNode" in schemas["client.dll"]["classes"]:
                scene_fields = schemas["client.dll"]["classes"]["CGameSceneNode"]["fields"]
                if "m_vecAbsOrigin" in scene_fields:
                    ENT["m_vecAbsOrigin_scene"] = scene_fields["m_vecAbsOrigin"]
                    
            log("entity fields updated: " + str(ENT))
        except Exception as e:
            log("schema parse failed: " + str(e))
    return offsets


class ViewMatrix:
    def __init__(self, data):
        self.m = data

    def world_to_screen(self, x, y, z):
        m = self.m
        w = m[12] * x + m[13] * y + m[14] * z + m[15]
        if w < 0.01:
            return None
        sx = (m[0] * x + m[1] * y + m[2] * z + m[3]) / w
        sy = (m[4] * x + m[5] * y + m[6] * z + m[7]) / w
        px = (sx + 1.0) * 0.5 * SCREEN_WIDTH
        py = (1.0 - sy) * 0.5 * SCREEN_HEIGHT
        return px, py


def read_matrix(pm, base, offsets):
    try:
        raw = pm.read_bytes(base + offsets["dwViewMatrix"], 64)
        vals = []
        for i in range(0, 64, 4):
            vals.append(ctypes.c_float.from_buffer_copy(raw[i:i + 4]).value)
        return ViewMatrix(vals)
    except Exception as e:
        log("read_matrix error: " + str(e))
        return None


def read_origin(pm, pawn, scene):
    # Приоритетно читаем из CGameSceneNode, так как это наиболее надежный источник абсолютных координат
    if scene:
        try:
            scene_origin_offset = ENT.get("m_vecAbsOrigin_scene", 0xC8)
            raw = pm.read_bytes(scene + scene_origin_offset, 12)
            ox = ctypes.c_float.from_buffer_copy(raw[0:4]).value
            oy = ctypes.c_float.from_buffer_copy(raw[4:8]).value
            oz = ctypes.c_float.from_buffer_copy(raw[8:12]).value
            if abs(ox) < 100000 and abs(oy) < 100000 and abs(oz) < 100000 and (ox != 0 or oy != 0 or oz != 0):
                return ox, oy, oz
        except Exception:
            pass
            
    # Фоллбэк на чтение из pawn (если схема не загрузилась, используется 0xD0)
    try:
        raw = pm.read_bytes(pawn + ENT.get("m_vecAbsOrigin", 0xD0), 12)
        ox = ctypes.c_float.from_buffer_copy(raw[0:4]).value
        oy = ctypes.c_float.from_buffer_copy(raw[4:8]).value
        oz = ctypes.c_float.from_buffer_copy(raw[8:12]).value
        if abs(ox) < 100000 and abs(oy) < 100000 and abs(oz) < 100000 and (ox != 0 or oy != 0 or oz != 0):
            return ox, oy, oz
    except Exception:
        pass
        
    return None


def read_bones(pm, pawn):
    try:
        scene = pm.read_longlong(pawn + ENT["m_pGameSceneNode"])
        if not scene:
            return None
        model_state = scene + SCENE["m_modelState"]
        bone_arr = pm.read_longlong(model_state + SCENE["m_boneArrayOffset"])
        if not bone_arr:
            return None
        bones = []
        stride = SCENE["boneStride"]
        for i in range(SCENE["maxBones"]):
            raw = pm.read_bytes(bone_arr + i * stride, 12)
            bx = ctypes.c_float.from_buffer_copy(raw[0:4]).value
            by = ctypes.c_float.from_buffer_copy(raw[4:8]).value
            bz = ctypes.c_float.from_buffer_copy(raw[8:12]).value
            bones.append((bx, by, bz))
        return bones
    except Exception:
        return None


def read_entities(pm, base, local_pawn, offsets):
    result = []
    raw_count = 0
    try:
        list_ptr = pm.read_longlong(base + offsets["dwEntityList"])
    except Exception as e:
        log("entitylist error: " + str(e))
        return result, raw_count
    if not list_ptr:
        return result, raw_count
        
    for i in range(1, 65):
        try:
            # Чтение указателя на чанк: смещение 0x10 + 0x8 * индекс_чанка
            chunk = pm.read_longlong(list_ptr + 0x8 * (i >> 9) + 0x10)
            if not chunk:
                continue
            
            # Чтение указателя на сущность: stride 0x70 (актуально для обновлений CS2 2024-2025)
            pawn = pm.read_longlong(chunk + ENTITY_STRIDE * (i & 0x1FF))
            if not pawn:
                continue
                
            raw_count += 1
            if pawn == local_pawn:
                continue
                
            health = pm.read_int(pawn + ENT["m_iHealth"])
            team = pm.read_int(pawn + ENT["m_iTeamNum"])
            life = pm.read_uchar(pawn + ENT["m_lifeState"])
            
            if health <= 0 or health > 100 or life != 0:
                continue
                
            scene = 0
            try:
                scene = pm.read_longlong(pawn + ENT["m_pGameSceneNode"])
            except Exception:
                pass
                
            origin = read_origin(pm, pawn, scene) if scene else None
            bones = read_bones(pm, pawn)
            result.append({"bones": bones, "origin": origin, "health": health, "team": team})
        except Exception:
            continue
            
    return result, raw_count


def build_skeleton_lines(bones, vm, color):
    screen_pts = []
    for bx, by, bz in bones:
        pt = vm.world_to_screen(bx, by, bz)
        screen_pts.append(pt)
    lines = []
    for a, b in BONE_PAIRS:
        if a >= len(screen_pts) or b >= len(screen_pts):
            continue
        pa = screen_pts[a]
        pb = screen_pts[b]
        if not pa or not pb:
            continue
        lines.append((pa[0], pa[1], pb[0], pb[1], color))
    return lines


def build_box_lines(origin, vm, color):
    ox, oy, oz = origin
    head = vm.world_to_screen(ox, oy, oz + 72)
    feet = vm.world_to_screen(ox, oy, oz)
    if not head or not feet:
        return []
    x1, y1 = head
    x2, y2 = feet
    w = abs(x2 - x1) + 40
    h = abs(y2 - y1)
    left = x1 - w / 2
    right = x1 + w / 2
    top = y1
    bottom = y1 + h
    return [
        (left, top, right, top, color),
        (right, top, right, bottom, color),
        (right, bottom, left, bottom, color),
        (left, bottom, left, top, color),
    ]


def main():
    offsets = resolve_offsets()
    log("Attaching to " + PROCESS_NAME + " ...")
    try:
        pm = pymem.Pymem(PROCESS_NAME)
        log("Attached OK, pid=" + str(pm.process_id))
    except Exception as e:
        log("Attach FAILED: " + str(e))
        log("Is CS2 running? Are you running as admin?")
        input("Press Enter to exit...")
        return

    try:
        module = pymem.process.module_from_name(pm.process_handle, MODULE_NAME)
        base = module.lpBaseOfDll
        log("Module " + MODULE_NAME + " base: 0x" + format(base, "X"))
    except Exception as e:
        log("Module lookup FAILED: " + str(e))
        input("Press Enter to exit...")
        return

    pygame.init()
    # Используем только NOFRAME. FULLSCREEN конфликтует с WS_EX_LAYERED и прозрачностью
    screen = pygame.display.set_mode((SCREEN_WIDTH, SCREEN_HEIGHT), pygame.NOFRAME)
    screen.fill((0, 0, 0))
    pygame.display.flip()
    
    # Надежное получение HWND окна
    try:
        hwnd = pygame.display.get_window_id()
    except Exception:
        try:
            hwnd = pygame.display.get_wm_info()["window"]
        except Exception:
            log("Failed to get window HWND")
            return

    # Настройка прозрачности и поведения окна
    win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE,
                           win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) | win32con.WS_EX_LAYERED | win32con.WS_EX_TRANSPARENT)
    win32gui.SetLayeredWindowAttributes(hwnd, 0, 0, win32con.LWA_COLORKEY)
    win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, SCREEN_WIDTH, SCREEN_HEIGHT, win32con.SWP_SHOWWINDOW)
    log("Overlay ready. Entering loop. Press ESC to exit.")

    tick_count = [0]

    while True:
        for event in pygame.event.get():
            if event.type == pygame.QUIT or (event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE):
                pygame.quit()
                sys.exit(0)
                
        screen.fill((0, 0, 0))
        lines = []
        try:
            local_pawn = pm.read_longlong(base + offsets["dwLocalPlayerPawn"])
            if tick_count[0] % 120 == 0:
                log("local_pawn=0x" + format(local_pawn, "X"))
                
            if local_pawn:
                local_team = pm.read_int(local_pawn + ENT["m_iTeamNum"])
                vm = read_matrix(pm, base, offsets)
                if vm:
                    ents, raw_count = read_entities(pm, base, local_pawn, offsets)
                    if tick_count[0] % 120 == 0:
                        bones_count = sum(1 for e in ents if e.get("bones"))
                        log("raw: " + str(raw_count) + " entities: " + str(len(ents)) + " bones: " + str(bones_count))
                        
                    for ent in ents:
                        color = COLOR_ENEMY if ent["team"] != local_team else COLOR_TEAM
                        if ent.get("bones"):
                            lines.extend(build_skeleton_lines(ent["bones"], vm, color))
                        elif ent.get("origin"):
                            lines.extend(build_box_lines(ent["origin"], vm, color))
        except Exception as e:
            log("tick error: " + str(e))
            
        for x1, y1, x2, y2, color in lines:
            pygame.draw.line(screen, color, (int(x1), int(y1)), (int(x2), int(y2)), LINE_WIDTH)
            
        pygame.display.flip()
        tick_count[0] += 1
        pygame.time.delay(16)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("FATAL: " + str(e))
        log(traceback.format_exc())
        input("Press Enter to exit...")

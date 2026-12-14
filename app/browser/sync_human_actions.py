"""同步页面交互。点击、滚动和输入只使用鼠标、键盘并校验目标。"""
import random
import math
import time
from typing import Tuple, Optional, List, Union

from playwright.sync_api import Page, ElementHandle

from loguru import logger

from . import keyboard_paste


# 行为档案参数（与 async 版一致）
# 注：hasty / skilled 两档为历史死配置，全仓实例化均走 casual（默认亦为 casual），
# 跨号随机分档属推测性防御本轮不做，故删除以免误导。
PROFILES = {
    "casual": {
        # 用户要求:单次鼠标操作(移动+悬停+按压)控制在 2s 内。camoufox humanize 已关,
        # 每步 mouse.move 仅 ~17ms,故点击总耗时=下列 sleep 预算之和。收紧后单次点击
        # 约:移动≤0.8 + 悬停≤0.25 + 按压前≤0.18 + 按下0.05~0.15 ≈ 最坏 1.4s(元素目标另加
        # scroll≤0.28),稳在 2s 内。
        "click_pre_delay": (0.06, 0.18),
        "hover_delay": (0.1, 0.25),
        "think_delay": (0.4, 1.0),
        "type_char_delay": (55, 110),
        "type_pause_prob": 0.08,
        "type_pause_range": (0.2, 0.5),
        "mouse_steps_range": (5, 9),
        "mouse_duration_range": (0.2, 0.45),
        "scroll_step_delay": (0.04, 0.08),
        "mistake_prob": 0.05,
        "typo_prob": 0.04,
    },
}


# ── 打字前的控制字符清洗(RCA 2026-08-17)────────────────────────────────────
#
# ``\t`` **不是**"插入一个制表符":在 tiptap(小红书编辑器)里 Tab 的语义是**跳到下一个
# 可聚焦元素**,敲下去焦点当场离开正文框,后面的字全落在别处。真号数据 100% 分离、零例外:
#
#     制表 23 / 18 / 17 / 12  → 真失败(4 单:号6 三篇 + 号7 一篇)
#     制表 0                  → 其余 16 单一个真失败都没有
#
# 制表符从哪来:平台回读正文的段落分隔实际形态是 ``\n\n\t\n\n``(带制表符),而台账
# ``content_text`` 是压平过的;调用方改用"更准的"平台现读当基底,就把制表符一起带回来了。
#
# 这里是**下游兜底**(上游清洗在 ``note_editing.apply_content_edit``)。两层都要,且共用
# 这一个函数 —— 各写一份的话两边规则迟早漂移,上游清成 A、下游清成 B,读回比对就成了
# 拿两把尺子量。
#
# 口径:``\t`` → **单个空格**(不是删除:行内制表符是词间分隔,删掉会把词粘成一坨);
# ``\r\n`` / 裸 ``\r`` → ``\n``(直接删会把两行粘成一行);``\n`` 原样保留(它是正文的
# 段落结构);其余 C0 控制字符与 DEL 剔除。**长度只减不增**,所以"编辑不许比原来更长"
# 那道闸不会被清洗本身撑破。
def sanitize_typing_text(text: str) -> str:
    """剔除会改变焦点/语义的控制字符,返回可以安全逐字敲进编辑器的文本。"""
    if not text:
        return text
    out = []
    for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
        if ch == "\n":
            out.append(ch)
        elif ch == "\t":
            out.append(" ")
        elif ch < " " or ch == "\x7f":
            continue
        else:
            out.append(ch)
    return "".join(out)


# 只读取布局和命中状态。鼠标滚轮的作用域取决于指针所在位置。
_HIT = """(el, [x, y]) => {
    if (!el.isConnected || window !== window.top || !Number.isFinite(x) || !Number.isFinite(y))
        return false;
    for (let node = el; node; node = node.parentElement || node.getRootNode().host) {
        const style = getComputedStyle(node);
        if (style.visibility !== 'visible' || style.opacity === '0' || node.inert) return false;
    }
    // 逐级验证 shadow host，避免命中的是遮在宿主上方的其他控件。
    for (let node = el; node; node = node.getRootNode().host) {
        const hit = node.getRootNode().elementFromPoint(x, y);
        if (!node.contains(hit)) return false;
    }
    return true;
}"""

_TARGET = """el => {
    const hit = """ + _HIT + """;
    const root = document.scrollingElement;
    if (!el.isConnected || !root || window !== window.top) return {error: '目标已脱离当前页面'};
    const panes = [];
    for (let p = el.parentElement || el.getRootNode().host; p && p !== root;
         p = p.parentElement || p.getRootNode().host) {
        if (/(auto|scroll|overlay)/.test(getComputedStyle(p).overflowY) && p.scrollHeight > p.clientHeight)
            panes.unshift(p);
    }
    panes.unshift(root);
    // 依次露出外层滚动区、内层滚动区和目标。使用真实可见的交集定位指针。
    let top = 0, bottom = innerHeight, left = 0, right = innerWidth;
    for (const [index, pane] of panes.entries()) {
        if (pane !== root) {
            const r = pane.getBoundingClientRect();
            top = Math.max(top, r.top + pane.clientTop);
            bottom = Math.min(bottom, r.top + pane.clientTop + pane.clientHeight);
            left = Math.max(left, r.left + pane.clientLeft);
            right = Math.min(right, r.left + pane.clientLeft + pane.clientWidth);
        }
        if (top >= bottom || left >= right) return {error: '滚动区不可见'};
        const next = panes[index + 1] || el;
        const r = next.getBoundingClientRect();
        const center = r.top + r.height / 2;
        if ((center >= top && center < bottom) || (r.top <= top && r.bottom >= bottom)) continue;
        const delta = center - (top + bottom) / 2;
        const available = delta > 0 ? pane.scrollHeight - pane.clientHeight - pane.scrollTop : pane.scrollTop;
        if (available < 1) continue;
        for (const fx of [0.5, 0.2, 0.8]) {
            for (const fy of [0.5, 0.25, 0.75]) {
                const point = [left + (right - left) * fx, top + (bottom - top) * fy];
                if (pane !== root && !hit(pane, point)) continue;
                let under = pane.getRootNode().elementFromPoint(...point);
                while (under && under !== pane && under !== root) {
                    if (/(auto|scroll|overlay)/.test(getComputedStyle(under).overflowY)
                        && under.scrollHeight > under.clientHeight) break;
                    under = under.parentElement || under.getRootNode().host;
                }
                if (under !== pane) continue;
                return {wheel: point, dy: Math.sign(delta) * Math.min(400, Math.abs(delta), available),
                        position: [index, pane.scrollTop]};
            }
        }
        return {error: '无法将指针定位到目标滚动区'};
    }
    // 文字按钮取可见中心。图标按钮有时外框无尺寸，改测可见图标本身。
    for (const item of [el, ...el.querySelectorAll('svg, img, i, [role=img]')]) {
        const r = item.getBoundingClientRect();
        const l = Math.max(r.left, left), t = Math.max(r.top, top);
        const w = Math.min(r.right, right) - l, h = Math.min(r.bottom, bottom) - t;
        if (w <= 0 || h <= 0) continue;
        const point = [l + w / 2, t + h / 2];
        if (hit(el, point) && (item === el || hit(item, point))) return {point};
    }
    return {error: '元素不可见或被遮挡'};
}"""

_CLICK_STATE = """(el, point) => {
    const hit = """ + _HIT + """;
    if (!hit(el, point)) return 'blocked';
    const disabled = ':disabled,[disabled],[aria-disabled=true i],[submit-disabled=true i],'
        + '[submit-loading=true i],[is-publish=false i],.disabled,.is-disabled,.btn-disabled';
    for (let node = el; node; node = node.getRootNode().host) {
        const actual = node.getRootNode().elementFromPoint(...point);
        if (actual?.closest(disabled)) return 'disabled';
    }
    return 'ready';
}"""


class SyncHumanActions:
    """同步版拟人化操作层

    所有与小红书页面的交互必须经过此层，禁止直接调用 Playwright API。
    """

    def __init__(self, page: Page, profile: str = "casual"):
        self.page = page
        self.params = PROFILES.get(profile, PROFILES["casual"])
        self.last_mouse_pos: Optional[Tuple[float, float]] = None
        self._action_count = 0
        logger.info(f"[SyncHuman] 初始化 | 行为档案: {profile}")

    # ══════════════════════════════════════════════════
    # 核心 API
    # ══════════════════════════════════════════════════

    def click(
        self,
        target: Union[ElementHandle, Tuple[float, float]],
        *,
        random_offset: bool = True,
        reason: str = "",
    ):
        """在实际命中的坐标点击一次。random_offset 只为兼容现有调用保留。"""
        self._action_count += 1
        fixed = isinstance(target, tuple)
        # 坐标调用也要锁定移动前的节点，防止悬停弹出的浮层接走点击。
        anchor = self.page.evaluate_handle(
            "([x, y]) => Number.isFinite(x) && Number.isFinite(y) ? document.elementFromPoint(x, y) : null",
            list(target),
        ) if fixed else None
        try:
            element = anchor.as_element() if fixed else target
            if element is None:
                raise RuntimeError(f"点击坐标不在页面内 | {reason}")
            for _ in range(3):
                point = target if fixed else self.scroll_to_element(element)
                self.page.mouse.move(*point)
                self.last_mouse_pos = tuple(point)
                self.page.wait_for_timeout(32)
                state = element.evaluate(_CLICK_STATE, list(point))
                if state == "ready":
                    self.page.mouse.down()
                    self.page.mouse.up()
                    logger.info(f"点击 ({point[0]:.0f}, {point[1]:.0f}) | {reason}")
                    return
                if state == "disabled":
                    self.page.wait_for_timeout(100)
                elif fixed:
                    break
            if state == "disabled":
                raise RuntimeError(f"目标处于禁用状态 | {reason}")
            raise RuntimeError(f"点击前目标移动或被遮挡 | {reason}")
        finally:
            if anchor is not None:
                anchor.dispose()

    def hover(
        self,
        target: Union[ElementHandle, Tuple[float, float]],
        *,
        reason: str = "",
    ):
        """拟人化悬停(贝塞尔移动到目标 + 停留,**不点击**)。

        用于"悬停才显出操作图标"类交互(如笔记管理卡片的删除按钮)。
        """
        self._action_count += 1
        if isinstance(target, tuple):
            hx, hy = target
        else:
            box = target.bounding_box()
            if not box:
                raise RuntimeError(f"[SyncHuman] 悬停目标坐标不可得 | {reason}")
            hx = box['x'] + box['width'] * random.uniform(0.3, 0.7)
            hy = box['y'] + box['height'] * random.uniform(0.3, 0.7)
        self._move_to(hx, hy)
        time.sleep(random.uniform(*self.params["hover_delay"]))
        logger.info(f"[SyncHuman] 悬停 ({hx:.0f}, {hy:.0f}) | {reason}")

    def type_text(
        self,
        target: Optional[ElementHandle],
        text: str,
        *,
        clear_first: bool = False,
        click_first: bool = True,
    ):
        """锁定当前编辑器，清空及整段粘贴前均核对焦点。"""
        self._action_count += 1
        text = sanitize_typing_text(text)
        if target is not None and click_first:
            self.click(target, reason="聚焦输入框")

        active = self.page.evaluate_handle("document.activeElement") if target is None else None
        editor = active if active is not None else target
        try:
            if clear_first:
                for key in ("ControlOrMeta+a", "Backspace"):
                    if not editor.evaluate(keyboard_paste.EDITOR_READY):
                        raise RuntimeError("目标未获焦或不可编辑，停止清空")
                    self.page.keyboard.press(key)

            if not editor.evaluate(keyboard_paste.EDITOR_READY):
                raise RuntimeError("目标未获焦或不可编辑，停止输入")
            if clear_first and not editor.evaluate("el => !(el.value ?? el.textContent)"):
                raise RuntimeError("输入框未清空，停止输入")
            if text:
                keyboard_paste.paste_text(self.page, text)
        finally:
            if active is not None:
                active.dispose()

    def press_key(self, key: str, *, reason: str = ""):
        """拟人化按键"""
        time.sleep(random.uniform(0.05, 0.2))
        self.page.keyboard.press(key)
        time.sleep(random.uniform(0.03, 0.1))

    def scroll(self, direction: str = "down", distance: int = None):
        """拟人化滚动（分段变速 + 偶尔回看）"""
        self._action_count += 1
        if distance is None:
            distance = random.randint(300, 800)
        if direction == "up":
            distance = -distance

        steps = random.randint(5, 12)
        step_dist = distance / steps

        for i in range(steps):
            t = i / steps
            speed = 1.0 - 0.5 * t
            actual = step_dist * speed * random.uniform(0.8, 1.2)
            self.page.mouse.wheel(0, actual)
            time.sleep(random.uniform(*self.params["scroll_step_delay"]))

        # 5% 概率回看
        if random.random() < 0.05:
            back = random.randint(100, 300)
            for _ in range(3):
                self.page.mouse.wheel(0, -back / 3)
                time.sleep(random.uniform(0.03, 0.08))
            time.sleep(random.uniform(0.5, 1.0))
            for _ in range(3):
                self.page.mouse.wheel(0, back / 3)
                time.sleep(random.uniform(0.03, 0.08))

        time.sleep(random.uniform(0.2, 0.5))

    def scroll_to_element(self, element: ElementHandle):
        """用滚轮逐层露出目标，返回可点击的视口坐标。"""
        previous = None
        for _ in range(64):
            step = element.evaluate(_TARGET)
            if "point" in step:
                return tuple(step["point"])
            if "error" in step:
                raise RuntimeError(step["error"])
            if step["position"] == previous:
                # wheel 异步生效，补一次回读，避免在滚动边界继续发滚轮事件。
                self.page.wait_for_timeout(100)
                current = element.evaluate(_TARGET)
                if current.get("position") == previous:
                    raise RuntimeError("滚动位置无进展")
                continue
            previous = step["position"]
            self.page.mouse.move(*step["wheel"])
            self.last_mouse_pos = tuple(step["wheel"])
            self.page.mouse.wheel(0, step["dy"])
            self.page.wait_for_timeout(60)
        raise RuntimeError("超出滚动步数，目标仍不可见")

    def navigate(self, url: str, *, wait_until: str = "domcontentloaded", timeout: int = 60000):
        """拟人化导航"""
        self._action_count += 1
        self.page.goto(url, wait_until=wait_until, timeout=timeout)
        time.sleep(random.uniform(0.5, 2.0))
        logger.info(f"[SyncHuman] 导航到 {url[:60]}...")

    def wait(self, min_s: float = 0.5, max_s: float = 2.0, *, context: str = ""):
        """拟人化等待（疲劳递增 + 抖动 + 手部微颤）"""
        base = random.uniform(min_s, max_s)
        fatigue = min(1.0 + (self._action_count // 20) * 0.1, 2.0)
        jitter = base * random.uniform(-0.15, 0.15)
        actual = max(0.1, (base + jitter) * fatigue)

        # 偶尔手部微颤
        if random.random() < 0.03 and self.last_mouse_pos:
            cx, cy = self.last_mouse_pos
            self.page.mouse.move(cx + random.uniform(-5, 5), cy + random.uniform(-5, 5))

        time.sleep(actual)

    def think(self):
        """思考延迟"""
        self.wait(*self.params["think_delay"], context="思考")

    # ══════════════════════════════════════════════════
    # 内部工具
    # ══════════════════════════════════════════════════

    def _move_to(self, x: float, y: float):
        """贝塞尔曲线鼠标移动（Fitts 距离缩放 + 缓入缓出 + 手部微颤）"""
        if self.last_mouse_pos:
            cx, cy = self.last_mouse_pos
        else:
            # H4 首次移动不从视口正中心冷启动（恒定中心是 tell），
            # 取一个靠近下部/合理落点的随机起点，指针整体连续性由 last_mouse_pos 跨操作携带。
            vp = self.page.viewport_size or {"width": 1366, "height": 768}
            w, h = vp["width"], vp["height"]
            cx = random.uniform(w * 0.2, w * 0.8)
            cy = random.uniform(h * 0.45, h * 0.9)

        dist = math.sqrt((x - cx) ** 2 + (y - cy) ** 2)

        # H1 Fitts：时长与步数随移动距离缩放，10px 微调与 400px 长移不再同速。
        base_steps = random.randint(*self.params["mouse_steps_range"])
        base_duration = random.uniform(*self.params["mouse_duration_range"])
        steps = base_steps + int(dist / 140)                       # 距离越远步数越多(每步仅~17ms往返)
        duration = base_duration * (1 + math.log2(dist / 120 + 1))  # 距离越远时长越长（对数缩放）
        duration = min(duration, 0.8)  # 上限 clamp 0.8s:满足"单次鼠标操作≤2s",长移也不拖拉

        path = self._bezier((cx, cy), (x, y), steps)

        # H2 缓入缓出：每步 sleep 按 ease-in-out 权重分配总时长——两端权重大（减速、每步耗时长）、
        # 中段权重小（加速、每步耗时短），而非等时步进。权重取 1-sin(pi*t)：端点 sin≈0 权重最大、
        # 中段 sin≈1 权重最小，正好实现「两端减速中段加速」。
        n_moves = max(1, len(path) - 1)
        weights = [1.0 - 0.7 * math.sin(math.pi * ((i + 0.5) / n_moves)) for i in range(n_moves)]
        w_sum = sum(weights) or 1.0

        for i, (px, py) in enumerate(path):
            # H3 手部微颤：中间落点叠加 ±1-2px 抖动，消除「完美解析贝塞尔零手颤」tell；
            # 末点不加抖动，保证指针精确落在目标坐标（不改点击落点语义）。
            if i < len(path) - 1:
                px += random.uniform(-2, 2)
                py += random.uniform(-2, 2)
            self.page.mouse.move(px, py)
            if i < n_moves:
                d = duration * weights[i] / w_sum + random.uniform(-0.01, 0.01)
                time.sleep(max(0.001, d))

        self.last_mouse_pos = (x, y)

    def _bezier(self, start: Tuple[float, float], end: Tuple[float, float], steps: int) -> List[Tuple[float, float]]:
        """三次贝塞尔曲线（控制点沿运动法向量偏移，任意方向都有自然弧）"""
        x0, y0 = start
        x3, y3 = end
        dx, dy = x3 - x0, y3 - y0
        dist = math.hypot(dx, dy) or 1.0
        # H3 单位法向量（垂直于运动方向）：让水平移动（dy≈0）与垂直移动（dx≈0）都产生横向弧，
        # 而非旧实现只在 y 方向偏移导致垂直移动零弧。偏移量按 dist 缩放（远移弧大、近移弧小）。
        nx, ny = -dy / dist, dx / dist
        off1 = random.uniform(-0.15, 0.15) * dist
        off2 = random.uniform(-0.15, 0.15) * dist
        cp1_x = x0 + dx * random.uniform(0.2, 0.4) + nx * off1
        cp1_y = y0 + dy * random.uniform(0.2, 0.4) + ny * off1
        cp2_x = x0 + dx * random.uniform(0.6, 0.8) + nx * off2
        cp2_y = y0 + dy * random.uniform(0.6, 0.8) + ny * off2

        points = []
        for i in range(steps + 1):
            t = i / steps
            px = (1-t)**3*x0 + 3*(1-t)**2*t*cp1_x + 3*(1-t)*t**2*cp2_x + t**3*x3
            py = (1-t)**3*y0 + 3*(1-t)**2*t*cp1_y + 3*(1-t)*t**2*cp2_y + t**3*y3
            points.append((px, py))
        return points

    def _hesitate(self, target_x: float, target_y: float):
        """模拟犹豫"""
        off_x = target_x + random.uniform(-80, 80)
        off_y = target_y + random.uniform(-80, 80)
        self._move_to(off_x, off_y)
        time.sleep(random.uniform(0.2, 0.6))

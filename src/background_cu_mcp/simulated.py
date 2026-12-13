"""M1 image/interaction fixture. This module never opens a native window."""

from io import BytesIO

from PIL import Image, ImageDraw, ImageFont


APPLICATION_ID = "simulated-form"
WIDTH, HEIGHT = 640, 360
EDITOR = (40, 110, 600, 172)
BUTTON = (40, 212, 210, 260)


def inside(point, rect):
    x, y = point
    left, top, right, bottom = rect
    return left <= x < right and top <= y < bottom


class SimulatedForm:
    width, height = WIDTH, HEIGHT
    geometry = (0, 0, WIDTH, HEIGHT)
    native_key = 0
    title = "Simulated task form"

    def action_method(self, kind):
        return "simulated"

    def __init__(self):
        self.text = ""
        self.caret = 0
        self.focus: str | None = None
        self.status = "Ready"
        self.wheel = 0
        self.action_count = 0

    def cancel(self):
        pass

    def close(self):
        return {"confirmed": True, "simulated_session_released": True, "native_resources": "NOT_CREATED"}

    def capture(self) -> bytes:
        image = Image.new("RGB", (WIDTH, HEIGHT), "#eef2f7")
        draw = ImageDraw.Draw(image)
        try:
            font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 18)
        except OSError:
            font = ImageFont.load_default(size=18)
        draw.rectangle((0, 0, WIDTH, 48), fill="#26354a")
        draw.text((20, 12), "SIMULATED - no Windows application", font=font, fill="white")
        draw.text((40, 76), "Task text", font=font, fill="#243447")
        draw.rectangle(EDITOR, fill="white", outline="#2563eb" if self.focus == "editor" else "#91a1b5", width=2)
        draw.text((52, 129), self.text[-40:], font=font, fill="#16283d")
        draw.rectangle(BUTTON, fill="#2563eb", outline="#172b49" if self.focus == "button" else "#2563eb", width=2)
        draw.text((65, 224), "Confirm", font=font, fill="white")
        draw.text((240, 225), self.status, font=font, fill="#243447")
        draw.text((40, 298), f"Actions: {self.action_count}   Focus: {self.focus or 'none'}   Wheel: {self.wheel}", font=font, fill="#46576c")
        stream = BytesIO()
        image.save(stream, format="PNG")
        return stream.getvalue()

    def preflight(self, kind: str, args: dict) -> str | None:
        if kind in {"click", "scroll"} and not (0 <= args["x"] < WIDTH and 0 <= args["y"] < HEIGHT):
            return "OUT_OF_SCOPE"
        if kind == "type_text":
            if self.focus != "editor":
                return "FOCUS_CHANGED"
            if len(self.text) + len(args["text"]) > 2048:
                return "OUT_OF_SCOPE"
        if kind == "press_key" and self.focus is None:
            return "FOCUS_CHANGED"
        return None

    def apply(self, kind: str, args: dict) -> None:
        self.action_count += 1
        if kind == "click":
            if args["button"] == "left":
                point = args["x"], args["y"]
                self.focus = "editor" if inside(point, EDITOR) else "button" if inside(point, BUTTON) else None
                if self.focus == "editor":
                    self.caret = len(self.text)
                if self.focus == "button":
                    self.status = "Confirmed"
        elif kind == "type_text":
            self.text = self.text[:self.caret] + args["text"] + self.text[self.caret:]
            self.caret += len(args["text"])
        elif kind == "scroll":
            self.wheel += args["delta_y"]
        elif kind == "press_key":
            key = args["key"]
            if key == "Tab":
                self.focus = "button" if self.focus == "editor" else "editor"
            elif key == "Escape":
                self.focus = None
            elif key == "Enter":
                self.status = "Confirmed" if self.focus == "button" else "Enter received"
            elif self.focus == "editor":
                if key in {"Home", "ArrowUp"}:
                    self.caret = 0
                elif key in {"End", "ArrowDown"}:
                    self.caret = len(self.text)
                elif key == "ArrowLeft":
                    self.caret = max(0, self.caret - 1)
                elif key == "ArrowRight":
                    self.caret = min(len(self.text), self.caret + 1)
                elif key == "Backspace" and self.caret:
                    self.text = self.text[:self.caret - 1] + self.text[self.caret:]
                    self.caret -= 1
                elif key == "Delete":
                    self.text = self.text[:self.caret] + self.text[self.caret + 1:]

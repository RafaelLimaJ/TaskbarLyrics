import os
import time
from functools import lru_cache
import urllib.request
import threading
from PyQt6.QtWidgets import (
    QWidget, QHBoxLayout, QVBoxLayout, QLabel, QSystemTrayIcon,
    QMenu, QApplication, QPushButton, QPlainTextEdit, QDialog
)
from PyQt6.QtGui import QPen, QPainter, QPainterPath, QColor, QFont, QFontMetrics, QPixmap, QIcon, QAction, QTransform
from PyQt6.QtCore import pyqtProperty, QPropertyAnimation, QEasingCurve, QRect, QPoint, Qt, QTimer, QRectF, pyqtSignal, QObject
import win32gui
import win32con
from config import CARD_WIDTH, CARD_HEIGHT, load_saved_position, log_debug, LOG_FILE, load_translate_setting, save_translate_setting, save_position, load_position_is_custom
from win32_utils import apply_overlay_window_styles, show_overlay_window, hide_overlay_window, get_taskbar_rect

def is_window_truly_visible(widget):
    """Verifica se a janela está visível tanto no estado do Qt quanto no pipeline nativo do Win32."""
    if not widget:
        return False
    if widget.isVisible():
        return True
    try:
        hwnd = int(widget.winId())
        if hwnd and win32gui.IsWindowVisible(hwnd):
            return True
    except Exception:
        pass
    return False

def rounded_path(rect, tl, tr, br, bl):
    """Retângulo com raio independente em cada canto (0 = canto reto, para encostar na borda da tela)."""
    x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
    p = QPainterPath()
    p.moveTo(x + tl, y)
    p.lineTo(x + w - tr, y)
    if tr:
        p.arcTo(x + w - 2 * tr, y, 2 * tr, 2 * tr, 90, -90)
    p.lineTo(x + w, y + h - br)
    if br:
        p.arcTo(x + w - 2 * br, y + h - 2 * br, 2 * br, 2 * br, 0, -90)
    p.lineTo(x + bl, y + h)
    if bl:
        p.arcTo(x, y + h - 2 * bl, 2 * bl, 2 * bl, -90, -90)
    p.lineTo(x, y + tl)
    if tl:
        p.arcTo(x, y, 2 * tl, 2 * tl, 180, -90)
    p.closeSubpath()
    return p


class UISignals(QObject):
    artwork_loaded = pyqtSignal(bytes)
    force_topmost = pyqtSignal()
    stop_playback = pyqtSignal()

GLOBAL_SIGNALS = UISignals()

# Estilo do cartão
FONT_MAIN_FAMILY = "Google Sans"   # linha principal
FONT_NEXT_FAMILY = "Google Sans"               # segunda linha
CARD_RADIUS = 12
CARD_DEFAULT_COLOR = (34, 28, 26)
ART_SIZE = 36
ISLAND_ART = 32
ISLAND_MARGIN = 16

# Cor do preenchimento karaokê (só existe com timing real por palavra): bem suave sobre o branco
FILL_COLOR = (255, 240, 180)
BG_COLOR = (140, 200, 255)   # cor do trecho entre parênteses (backing vocals / outro cantor)


@lru_cache(maxsize=512)
def parse_runs(text):
    """Remove os parênteses e marca o trecho interno como 'secundário'.
    Retorna (texto_exibido, runs[(ini, fim, secundario)], mapa orig->exibido, mantido[orig])."""
    if "(" not in text and ")" not in text:
        return text, ((0, len(text), False),), None, None
    disp = []
    kept = []
    mapping = []
    kinds = []
    depth = 0
    for ch in text:
        mapping.append(len(disp))
        if ch == "(":
            depth += 1
            kept.append(False)
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            kept.append(False)
            continue
        is_bg = depth > 0
        if disp and kinds[-1] != is_bg and disp[-1] != " " and ch not in " ,.!?;:":
            disp.append(" ")
            kinds.append(kinds[-1])
        disp.append(ch)
        kinds.append(is_bg)
        kept.append(True)
    mapping.append(len(disp))
    runs = []
    for i, k in enumerate(kinds):
        if runs and runs[-1][2] == k:
            runs[-1] = (runs[-1][0], i + 1, k)
        else:
            runs.append((i, i + 1, k))
    return "".join(disp), tuple(runs), tuple(mapping), tuple(kept)


class KaraokeLineWidget(QWidget):
    """Widget de texto com renderização dupla, slide-up animado e preenchimento karaokê a 60 FPS."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.current_text = ""
        self.prev_text = ""
        self.next_text = ""
        self.progress = 0.0
        self.is_card_mode = False
        self.is_translate_mode = False
        self.sync_mode = "estimate"
        self.next_glow = None   # 0..1 até o próximo verso; None = segunda linha no brilho normal

        self.transition_start_time = 0.0
        self.transition_duration = 0.24  # 240ms cubic ease
        self.soft_transition_duration = 0.45   # sem karaokê

        self.font_main = QFont(FONT_MAIN_FAMILY, 11, QFont.Weight.Bold)
        self.font_main.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
        self.font_symbol = QFont("Microsoft YaHei UI", 13, QFont.Weight.Bold)
        self.font_symbol.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
        self.font_next = QFont(FONT_NEXT_FAMILY, 9, QFont.Weight.Bold)
        self.font_next.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)

    def _has_karaoke(self):
        """Preenchimento só com timing real por palavra; sem isso ele não acompanha o canto."""
        return self.sync_mode == "word"

    def set_state(self, current_text, next_text, progress, is_card_mode, is_translate_mode=False, next_glow=None):
        if next_glow != self.next_glow:
            self.next_glow = next_glow
            self.update()
        text_changed = (self.current_text != current_text)
        next_text = next_text.replace("(", "").replace(")", "")

        if text_changed and not is_card_mode and not self.is_card_mode and self.current_text:
            self.prev_text = self.current_text
            self.transition_start_time = time.perf_counter()

        if (text_changed or
            self.next_text != next_text or
            self.is_card_mode != is_card_mode or
            self.is_translate_mode != is_translate_mode or
            abs(self.progress - progress) > 0.002):
            self.current_text = current_text
            self.next_text = next_text
            self.progress = max(0.0, min(1.0, progress))
            self.is_card_mode = is_card_mode
            self.is_translate_mode = is_translate_mode
            self.update()

    def keep_animating(self):
        if time.perf_counter() - self.transition_start_time < self.soft_transition_duration + 0.05:
            self.update()

    def _next_alpha(self, default):
        """Sem karaokê, o próximo verso vai acendendo conforme chega a hora dele."""
        if self.next_glow is None:
            return default
        return int(120 + 120 * self.next_glow)

    def _draw_text_with_shadow(self, painter, x, y, text, font, text_color, shadow_alpha=160):
        """Desenha texto com sombra suave para legibilidade perfeita sobre fundos claros."""
        painter.setFont(font)
        # Sombra sutil projetada para contraste instantâneo
        if shadow_alpha > 0:
            painter.setPen(QColor(0, 0, 0, shadow_alpha))
            painter.drawText(x + 1, y + 1, text)
        painter.setPen(text_color)
        painter.drawText(x, y, text)

    def _draw_main_text(self, painter, y, text, font, alpha, shadow_alpha):
        """Linha principal (camada apagada), sem parênteses e com cor própria no trecho secundário."""
        disp, runs, _, _ = parse_runs(text)
        if len(runs) == 1 and not runs[0][2]:
            self._draw_text_with_shadow(painter, 0, y, disp, font, QColor(255, 255, 255, alpha), shadow_alpha)
            return
        fm = QFontMetrics(font)
        for start, end, is_bg in runs:
            x = fm.horizontalAdvance(disp[:start])
            r, g, b = BG_COLOR if is_bg else (255, 255, 255)
            self._draw_text_with_shadow(painter, x, y, disp[start:end], font, QColor(r, g, b, alpha), shadow_alpha)

    def _draw_smooth_text(self, painter, y, text, font, scale, alpha, shadow_alpha):
        """Texto como vetor: posição e tamanho fracionários. drawText arredonda para pixel
        inteiro, e a animação sai em degraus."""
        if alpha <= 3:
            return
        disp, runs, _, _ = parse_runs(text)
        fm = QFontMetrics(font)
        painter.save()
        painter.translate(0.0, y)
        painter.scale(scale, scale)
        for start, end, is_bg in runs:
            path = QPainterPath()
            path.addText(float(fm.horizontalAdvance(disp[:start])), 0.0, font, disp[start:end])
            if shadow_alpha > 0:
                painter.fillPath(path.translated(1.0, 1.0), QColor(0, 0, 0, shadow_alpha))
            r, g, b = BG_COLOR if is_bg else (255, 255, 255)
            painter.fillPath(path, QColor(r, g, b, alpha))
        painter.restore()

    def _paint_soft_transition(self, painter, t):
        """Troca sem karaokê: a 2a linha sobe e cresce até virar a principal."""
        ease = t * t * (3.0 - 2.0 * t)
        font_of = lambda text, normal: self.font_symbol if text.strip() == "♪" else normal
        small = self.font_next.pointSizeF() / self.font_main.pointSizeF()

        self._draw_smooth_text(painter, 16 - 16 * ease, self.prev_text, font_of(self.prev_text, self.font_main),
                               1.0, int(255 * (1.0 - ease)), int(150 * (1.0 - ease)))
        self._draw_smooth_text(painter, 32 - 16 * ease, self.current_text, font_of(self.current_text, self.font_main),
                               small + (1.0 - small) * ease, int(240 + 15 * ease), int(120 + 60 * ease))
        if self.next_text:
            self._draw_smooth_text(painter, 38 - 6 * ease, self.next_text, font_of(self.next_text, self.font_next),
                                   1.0, int(self._next_alpha(175) * ease), int(140 * ease))

    def _fill_width(self, text, font, progress):
        """Posição em pixels do preenchimento: o progresso é uma posição de caractere no texto original."""
        disp, _, mapping, kept = parse_runs(text)
        fm = QFontMetrics(font)
        if mapping is None:
            return int(fm.horizontalAdvance(disp) * progress)
        pos = max(0.0, min(1.0, progress)) * len(text)
        i = int(pos)
        if i >= len(text):
            return fm.horizontalAdvance(disp) + 2
        d0 = mapping[i]
        w = fm.horizontalAdvance(disp[:d0])
        if kept[i] and d0 < len(disp):
            w += (pos - i) * fm.horizontalAdvance(disp[d0])
        return int(w)

    def _draw_main_fill(self, painter, y, text, font, progress):
        disp, runs, _, _ = parse_runs(text)
        fill_w = self._fill_width(text, font, progress)
        fm = QFontMetrics(font)
        painter.save()
        painter.setClipRect(0, y - 16, fill_w, 24)
        for start, end, is_bg in runs:
            x = fm.horizontalAdvance(disp[:start])
            r, g, b = BG_COLOR if is_bg else FILL_COLOR
            painter.setFont(font)
            painter.setPen(QColor(r, g, b, 255))
            painter.drawText(x, y, disp[start:end])
        painter.restore()

    def paintEvent(self, event):
        if not self.current_text and not self.next_text:
            if getattr(self, 'move_hint', False):
                p = QPainter(self)
                p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
                self._draw_text_with_shadow(p, 0, 22, "Arraste para mover", self.font_main, QColor(255, 255, 255, 200), 160)
                p.end()
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)

        line_y = 16
        avail_w = self.width()

        # MODO CARD LIMPO (Título + Artista)
        if self.is_card_mode:
            self._draw_text_with_shadow(painter, 0, line_y, self.current_text, self.font_main, QColor(255, 255, 255, 255), 180)
            if self.next_text:
                self._draw_text_with_shadow(painter, 0, line_y + 16, self.next_text, self.font_next, QColor(255, 255, 255, 185), 150)
            painter.end()
            return

        # TRANSIÇÃO ANIMADA SUBINDO (SLIDE-UP)
        now = time.perf_counter()
        elapsed = now - self.transition_start_time
        # Sem karaokê não há como antecipar o verso, então a troca é mais lenta e suave
        soft = not self._has_karaoke()
        duration = self.soft_transition_duration if soft else self.transition_duration
        in_transition = (elapsed < duration and self.prev_text)

        if in_transition and soft:
            self._paint_soft_transition(painter, min(1.0, elapsed / duration))
            painter.end()
            return

        if in_transition:
            t = min(1.0, elapsed / self.transition_duration)
            ease = 1.0 - (1.0 - t) ** 3
            delta_y = int(16 * ease)

            # 1. Linha anterior sobe e desaparece
            prev_alpha = int(255 * (1.0 - ease))
            if prev_alpha > 5:
                s_alpha = int(150 * (1.0 - ease))
                self._draw_main_text(painter, 16 - delta_y, self.prev_text, self.font_main, prev_alpha, s_alpha)

            # 2. Nova linha sobe para a posição principal
            curr_y = 32 - delta_y
            curr_alpha = int(150 + 105 * ease)
            s_alpha = int(180 * ease)
            is_note_trans = (self.current_text.strip() == "♪")
            active_font_trans = self.font_symbol if is_note_trans else self.font_main
            self._draw_main_text(painter, curr_y, self.current_text, active_font_trans, curr_alpha, s_alpha)

            # Preenchimento enquanto sobe
            if self.progress > 0.0 and (is_note_trans or self._has_karaoke()):
                fm = QFontMetrics(active_font_trans)
                tw = fm.horizontalAdvance(parse_runs(self.current_text)[0])
                if tw > 0:
                    if is_note_trans:
                        note_h = 24
                        fill_h = int(note_h * self.progress)
                        clip_y = curr_y - fill_h + 4
                        painter.save()
                        painter.setClipRect(-2, clip_y, tw + 8, fill_h + 4)
                        painter.setFont(active_font_trans)
                        painter.setPen(QColor(255, 255, 255, 255))
                        painter.drawText(0, curr_y, self.current_text)
                        painter.restore()
                    else:
                        self._draw_main_fill(painter, curr_y, self.current_text, active_font_trans, self.progress)


            # 3. Próximo verso entra embaixo (ou tradução com karaokê)
            if self.next_text:
                is_note_trans_next = (self.next_text.strip() == "♪")
                font_trans_next = self.font_symbol if is_note_trans_next else self.font_next
                next_y = int(38 - 6 * ease)
                next_alpha = int(self._next_alpha(175) * ease)
                s_alpha = int(140 * ease)
                self._draw_text_with_shadow(painter, 0, next_y, self.next_text, font_trans_next, QColor(255, 255, 255, next_alpha), s_alpha)

                # Karaokê na segunda linha APENAS se o modo de tradução estiver ativado
                if self.is_translate_mode and self.progress > 0.0 and (is_note_trans_next or self._has_karaoke()):
                    fm_n = QFontMetrics(font_trans_next)
                    tw_n = fm_n.horizontalAdvance(self.next_text)
                    if tw_n > 0:
                        if is_note_trans_next:
                            note_h_n = 20
                            fill_h_n = int(note_h_n * self.progress)
                            clip_y_n = next_y - fill_h_n + 3
                            painter.save()
                            painter.setClipRect(-2, clip_y_n, tw_n + 8, fill_h_n + 4)
                            painter.setFont(font_trans_next)
                            painter.setPen(QColor(255, 255, 255, 255))
                            painter.drawText(0, next_y, self.next_text)
                            painter.restore()
                        else:
                            act_w_n = int(tw_n * self.progress)
                            painter.save()
                            painter.setClipRect(0, next_y - 12, act_w_n, 20)
                            painter.setFont(font_trans_next)
                            painter.setPen(QColor(255, 255, 255, 255))
                            painter.drawText(0, next_y, self.next_text)
                            painter.restore()

            painter.end()
            return

        # MODO KARAOKÊ ESTÁVEL
        is_note = (self.current_text.strip() == "♪")
        active_font = self.font_symbol if is_note else self.font_main

        fm = QFontMetrics(active_font)
        text_w = fm.horizontalAdvance(parse_runs(self.current_text)[0])

        offset_x = 0
        if text_w > avail_w:
            max_scroll = text_w - avail_w + 14
            offset_x = -int(max_scroll * self.progress)

        painter.save()
        painter.translate(offset_x, 0)
        # Linha principal com sombra para garantir leitura
        fill = is_note or self._has_karaoke()
        self._draw_main_text(painter, line_y, self.current_text, active_font, 140 if fill else 255, 160)

        if fill and self.progress > 0.0 and text_w > 0:
            if is_note:
                # Efeito Copo (enchia igual um copo: de baixo para cima)
                # Altura total do caractere da nota
                note_h = 24
                fill_h = int(note_h * self.progress)
                clip_y = line_y - fill_h + 4
                painter.setClipRect(-2, clip_y, text_w + 8, fill_h + 4)
                painter.setFont(active_font)
                painter.setPen(QColor(255, 255, 255, 255))
                painter.drawText(0, line_y, self.current_text)
            else:
                # Texto normal preenche da esquerda para a direita
                self._draw_main_fill(painter, line_y, self.current_text, active_font, self.progress)
        painter.restore()

        # 2. SEGUNDA LINHA (Tradução com karaokê em branco puro OU Próximo Verso estático)
        if self.next_text:
            is_note_next = (self.next_text.strip() == "♪")
            font_line2 = self.font_symbol if is_note_next else self.font_next
            line2_y = line_y + 16

            fm2 = QFontMetrics(font_line2)
            tw2 = fm2.horizontalAdvance(self.next_text)

            offset2_x = 0
            if tw2 > avail_w:
                max_scroll2 = tw2 - avail_w + 14
                offset2_x = -int(max_scroll2 * self.progress)

            painter.save()
            painter.translate(offset2_x, 0)
            # Linha de fundo secundária (translúcida suave)
            self._draw_text_with_shadow(painter, 0, line2_y, self.next_text, font_line2, QColor(255, 255, 255, self._next_alpha(140)), 120)

            # Efeito Karaokê na segunda linha APENAS se estiver com o modo de tradução ativado
            if self.is_translate_mode and self.progress > 0.0 and tw2 > 0 and (is_note_next or self._has_karaoke()):
                if is_note_next:
                    # Efeito copo na nota musical secundária
                    note_h2 = 20
                    fill_h2 = int(note_h2 * self.progress)
                    clip_y2 = line2_y - fill_h2 + 3
                    painter.setClipRect(-2, clip_y2, tw2 + 8, fill_h2 + 4)
                    painter.setFont(font_line2)
                    painter.setPen(QColor(255, 255, 255, 255))
                    painter.drawText(0, line2_y, self.next_text)
                else:
                    # Preenchimento branco puro destacando simultaneamente a tradução
                    act_w2 = int(tw2 * self.progress)
                    painter.setClipRect(0, line2_y - 14, act_w2, 22)
                    painter.setFont(font_line2)
                    painter.setPen(QColor(255, 255, 255, 255))
                    painter.drawText(0, line2_y, self.next_text)
            painter.restore()

        painter.end()

def create_tray_icon():
    pix = QPixmap(32, 32)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    painter.setBrush(QColor(255, 0, 0))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(2, 2, 28, 28)

    painter.setFont(QFont("Segoe UI Symbol", 13, QFont.Weight.Bold))
    painter.setPen(QColor(255, 255, 255))
    painter.drawText(QRectF(0, 0, 32, 32), Qt.AlignmentFlag.AlignCenter, "♪")
    painter.end()
    return QIcon(pix)

class LogViewerDialog(QDialog):
    """Janela de visualização e monitoramento de logs em tempo real com auto-scroll."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("TaskbarLyrics - Logs do Sistema em Tempo Real")
        self.resize(780, 500)
        self.setStyleSheet("""
            QDialog {
                background-color: #121214;
                color: #e4e4e7;
                font-family: 'Segoe UI', sans-serif;
            }
            QPlainTextEdit {
                background-color: #18181b;
                color: #d4d4d8;
                font-family: 'Consolas', 'Cascadia Code', monospace;
                font-size: 11px;
                border: 1px solid #27272a;
                border-radius: 6px;
                padding: 10px;
                line-height: 1.4;
            }
            QPushButton {
                background-color: #27272a;
                color: #f4f4f5;
                border: 1px solid #3f3f46;
                border-radius: 4px;
                padding: 6px 14px;
                font-size: 12px;
                font-weight: 500;
            }
            QPushButton:hover {
                background-color: #3f3f46;
            }
            QPushButton#btnOpenNotepad {
                background-color: #2563eb;
                color: #ffffff;
                border: 1px solid #3b82f6;
            }
            QPushButton#btnOpenNotepad:hover {
                background-color: #1d4ed8;
            }
            QLabel {
                font-size: 12px;
                color: #d4d4d8;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        # Header com status e botão de abrir arquivo
        header = QHBoxLayout()
        self.lbl_status = QLabel("🟢 Monitor de Logs Ativo")
        self.lbl_status.setStyleSheet("color: #22c55e; font-weight: bold; font-size: 13px;")
        header.addWidget(self.lbl_status)
        header.addStretch()

        self.btn_notepad = QPushButton("📂 Abrir Arquivo no Bloco de Notas")
        self.btn_notepad.setObjectName("btnOpenNotepad")
        self.btn_notepad.clicked.connect(self.open_in_notepad)
        header.addWidget(self.btn_notepad)
        layout.addLayout(header)

        # Área de texto dos logs
        self.log_text = QPlainTextEdit(self)
        self.log_text.setReadOnly(True)
        self.log_text.setMaximumBlockCount(2000)
        layout.addWidget(self.log_text)

        # Botões inferiores
        bottom = QHBoxLayout()
        self.btn_clear = QPushButton("Limpar Visualização")
        self.btn_clear.clicked.connect(self.log_text.clear)
        bottom.addWidget(self.btn_clear)

        self.btn_copy = QPushButton("Copiar Todos os Logs")
        self.btn_copy.clicked.connect(self.copy_to_clipboard)
        bottom.addWidget(self.btn_copy)

        bottom.addStretch()

        self.btn_close = QPushButton("Fechar")
        self.btn_close.clicked.connect(self.hide)
        bottom.addWidget(self.btn_close)
        layout.addLayout(bottom)

        self.file_pos = 0
        self.load_initial_logs()

        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(self.poll_new_logs)
        self.poll_timer.start(250)

    def load_initial_logs(self):
        try:
            if os.path.exists(LOG_FILE):
                size = os.path.getsize(LOG_FILE)
                read_start = max(0, size - 32768)
                with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
                    f.seek(read_start)
                    content = f.read()
                    self.file_pos = f.tell()
                self.log_text.setPlainText(content)
                self.log_text.moveCursor(self.log_text.textCursor().MoveOperation.End)
        except Exception:
            pass

    def poll_new_logs(self):
        try:
            if not self.isVisible():
                return
            if os.path.exists(LOG_FILE):
                curr_size = os.path.getsize(LOG_FILE)
                if curr_size < self.file_pos:
                    self.file_pos = 0
                if curr_size > self.file_pos:
                    with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
                        f.seek(self.file_pos)
                        new_content = f.read()
                        self.file_pos = f.tell()
                    if new_content:
                        self.log_text.moveCursor(self.log_text.textCursor().MoveOperation.End)
                        self.log_text.insertPlainText(new_content)
                        self.log_text.moveCursor(self.log_text.textCursor().MoveOperation.End)
        except Exception:
            pass

    def open_in_notepad(self):
        try:
            os.startfile(LOG_FILE)
        except Exception as e:
            log_debug(f"Erro ao abrir LOG_FILE: {e}")

    def copy_to_clipboard(self):
        QApplication.clipboard().setText(self.log_text.toPlainText())

class TaskbarLyricsWidget(QWidget):
    """Janela principal do TaskbarLyrics com efeito vidro, capa e persistência de topo."""

    def __init__(self, state_manager):
        super().__init__()
        self.state = state_manager
        self.current_art_url = ""
        self.log_viewer = None

        GLOBAL_SIGNALS.artwork_loaded.connect(self.on_artwork_loaded)
        GLOBAL_SIGNALS.force_topmost.connect(self.enforce_topmost)
        GLOBAL_SIGNALS.stop_playback.connect(self.on_stop_playback)

        self.init_ui()
        self.init_tray()
        self.apply_saved_position()

        # Timer de renderização a 60 FPS (16ms)
        self.render_timer = QTimer(self)
        self.render_timer.timeout.connect(self.on_render_tick)
        self.render_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.render_timer.start(16)

        # Timer de verificação de topmost e timeout de inatividade
        self.topmost_timer = QTimer(self)
        self.topmost_timer.timeout.connect(self.check_status)
        self.topmost_timer.start(150)

        # Some quando o cursor (visível) passa por cima; volta quando ele sai
        self.hover_opacity = 1.0
        self.hover_timer = QTimer(self)
        self.hover_timer.timeout.connect(self.check_mouse_hover)
        self.hover_timer.start(30)

    def check_mouse_hover(self):
        if getattr(self, 'move_mode', False):
            return
        if not is_window_truly_visible(self):
            return
        try:
            flags, _, (x, y) = win32gui.GetCursorInfo()
            left, top, right, bottom = win32gui.GetWindowRect(int(self.winId()))
        except Exception:
            return

        # Cursor escondido (comum em jogos) não conta, mesmo que a posição passe por cima
        cursor_visible = bool(flags & 0x1)
        margin = 10
        over = cursor_visible and (left - margin) <= x <= (right + margin) and (top - margin) <= y <= (bottom + margin)

        now = time.perf_counter()
        dt = min(0.1, now - getattr(self, "hover_last_tick", now))
        self.hover_last_tick = now

        # Some e volta no mesmo tempo (0,1s), calculado pelo tempo real entre os ticks
        target = 0.0 if over else 1.0
        step = dt / 0.1
        if self.hover_opacity != target:
            if self.hover_opacity < target:
                self.hover_opacity = min(target, self.hover_opacity + step)
            else:
                self.hover_opacity = max(target, self.hover_opacity - step)
            self.setWindowOpacity(self.hover_opacity)

    def init_ui(self):
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.WindowTransparentForInput |
            Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

        layout = QHBoxLayout()
        layout.setContentsMargins(6, 4, 12, 4)
        layout.setSpacing(12)

        self.lbl_art = QLabel()
        self.lbl_art.setFixedSize(ART_SIZE, ART_SIZE)
        self.lbl_art.setStyleSheet("background: rgba(255,255,255,0.06); border-radius: 7px;")
        self.lbl_art.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.set_default_art()

        self.karaoke_widget = KaraokeLineWidget(self)

        layout.addWidget(self.lbl_art)
        layout.addWidget(self.karaoke_widget, 1)
        self.setLayout(layout)

        self.island = True
        self._morph = 1.0
        self._island_w = self.island_width()
        self._set_morph(1.0)
        self.resize(self._island_w, CARD_HEIGHT)
        self.hide_window()

    def show_window(self):
        self.show()
        try:
            hwnd = int(self.winId())
            show_overlay_window(hwnd, click_through=not getattr(self, 'move_mode', False))
        except Exception:
            pass

    def hide_window(self):
        self.hide()
        try:
            hwnd = int(self.winId())
            hide_overlay_window(hwnd)
        except Exception:
            pass

    def init_tray(self):
        self.tray = QSystemTrayIcon(self)
        self.tray.setIcon(create_tray_icon())
        self.tray.setToolTip("TaskbarLyrics")

        menu = QMenu()
        menu.setStyleSheet("""
            QMenu {
                background-color: #202020;
                color: #FFFFFF;
                border: 1px solid #333333;
                border-radius: 6px;
                padding: 4px;
            }
            QMenu::item {
                padding: 6px 20px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: #FF0000;
                color: #FFFFFF;
            }
        """)

        title_action = QAction("🎵 TaskbarLyrics (Ativo)", self)
        title_action.setEnabled(False)
        menu.addAction(title_action)
        menu.addSeparator()

        # Opção de Tradução para Português (PT-BR)
        init_trans = load_translate_setting()
        self.state.set_translate_enabled(init_trans)

        self.translate_action = QAction("🌐 Traduzir para Português (PT)", self)
        self.translate_action.setCheckable(True)
        self.translate_action.setChecked(init_trans)
        self.translate_action.triggered.connect(self.on_toggle_translate)
        menu.addAction(self.translate_action)

        self.move_action = QAction("✥ Mover letras (arrastar com o mouse)", self)
        self.move_action.setCheckable(True)
        self.move_action.triggered.connect(self.on_toggle_move)
        menu.addAction(self.move_action)
        menu.addSeparator()

        logs_action = QAction("📜 Ver Logs em Tempo Real", self)
        logs_action.triggered.connect(self.show_log_viewer)
        menu.addAction(logs_action)

        open_file_action = QAction("📂 Abrir TaskbarLyrics.log", self)
        open_file_action.triggered.connect(self.open_log_file_direct)
        menu.addAction(open_file_action)
        menu.addSeparator()

        quit_action = QAction("❌ Fechar Letras", self)
        quit_action.triggered.connect(QApplication.instance().quit)
        menu.addAction(quit_action)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self.on_tray_activated)
        self.tray.show()

    def _get_morph(self):
        return getattr(self, '_morph', 0.0)

    def _set_morph(self, m):
        """Transformação cartão -> ilha: capa, margens e (na pintura) cantos/cores acompanham o valor m."""
        self._morph = m
        size = round(ART_SIZE + (ISLAND_ART - ART_SIZE) * m)
        rad = 7 + (size / 2 - 7) * m
        key = (size, round(rad, 1))
        if getattr(self, '_art_cache_key', None) != key:
            self._art_cache_key = key
            self.lbl_art.setFixedSize(size, size)
            src = getattr(self, '_art_src', None)
            if src is not None:
                self.lbl_art.setPixmap(self.get_rounded_pixmap(src, size, rad))
        self.layout().setContentsMargins(round(6 + 2 * m), 4, round(12 + 6 * m), 4)
        self.update()

    morph = pyqtProperty(float, _get_morph, _set_morph)

    def apply_art_style(self):
        self._art_cache_key = None
        self._set_morph(self._get_morph())

    def island_width(self):
        """Largura da cápsula = capa + a maior das duas linhas (limitada), como a Dynamic Island que se ajusta ao conteúdo."""
        k = self.karaoke_widget
        t1 = parse_runs(k.current_text)[0]
        t2 = k.next_text.replace("(", "").replace(")", "")
        w1 = QFontMetrics(k.font_main).horizontalAdvance(t1)
        w2 = QFontMetrics(k.font_next).horizontalAdvance(t2)
        text_w = max(w1, w2, 120)
        return int(max(260, min(ISLAND_ART + 12 + text_w + 8 + 18 + 8, 600)))

    def animate_island(self, rect, duration=420, overshoot=True):
        anim = QPropertyAnimation(self, b"geometry", self)
        anim.setDuration(duration)
        anim.setEasingCurve(QEasingCurve.Type.OutBack if overshoot else QEasingCurve.Type.OutCubic)
        anim.setStartValue(self.geometry())
        anim.setEndValue(rect)
        old = getattr(self, "_move_anim", None)
        if old is not None:
            old.stop()
        self._move_anim = anim
        anim.start()

    def island_rect(self, w):
        r = self.compute_card_rect()
        return QRect(r.x(), r.y(), w, r.height())

    def fit_island_width(self):
        """Expande/contrai a cápsula (com mola) quando a linha de letra muda de tamanho."""
        if getattr(self, '_morphing', False):
            return
        w = self.island_width()
        if abs(w - getattr(self, '_island_w', 0)) > 8:
            self._island_w = w
            self.animate_island(self.island_rect(w), 320, overshoot=self.karaoke_widget._has_karaoke())

    def on_toggle_move(self, checked):
        """Libera o cartão para arrastar; ao desligar, salva a posição e volta a deixar os cliques passarem."""
        self.move_mode = bool(checked)
        self._drag_offset = None
        self.karaoke_widget.move_hint = self.move_mode
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, not self.move_mode)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not self.move_mode)
        if self.move_mode:
            self.hover_opacity = 1.0
            self.setWindowOpacity(1.0)
            self.setCursor(Qt.CursorShape.SizeAllCursor)
        else:
            self.unsetCursor()
            save_position(self.x(), self.y())
            log_debug(f"[UI] Posição salva: x={self.x()} y={self.y()}")
        self.show_window()
        self.update()

    def mousePressEvent(self, event):
        if getattr(self, 'move_mode', False) and event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event):
        if getattr(self, '_drag_offset', None) is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)

    def mouseReleaseEvent(self, event):
        if getattr(self, '_drag_offset', None) is not None:
            self._drag_offset = None
            save_position(self.x(), self.y())

    def on_toggle_translate(self, checked):
        save_translate_setting(checked)
        self.state.set_translate_enabled(checked)
        log_debug(f"[UI] Tradução alternada pelo usuário no menu: {checked}")

    def on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.show_log_viewer()

    def show_log_viewer(self):
        if not self.log_viewer:
            self.log_viewer = LogViewerDialog(None)
        self.log_viewer.show()
        self.log_viewer.raise_()
        self.log_viewer.activateWindow()

    def open_log_file_direct(self):
        try:
            os.startfile(LOG_FILE)
        except Exception as e:
            log_debug(f"Erro ao abrir arquivo de log: {e}")

    def compute_card_rect(self):
        """Retângulo do cartão encaixado na barra de tarefas (altura e posição vertical); x vem do arquivo."""
        x, y = load_saved_position()
        h = CARD_HEIGHT
        tb = get_taskbar_rect()
        if tb and not load_position_is_custom():
            left, top, right, bottom = tb
            tb_h = bottom - top
            if 0 < tb_h < 200 and top > 100:          # barra embaixo
                h = max(32, min(CARD_HEIGHT, tb_h - 4))
                y = top + (tb_h - h) // 2
        return QRect(x, y, getattr(self, '_island_w', CARD_WIDTH), h)

    def apply_saved_position(self):
        r = self.compute_card_rect()
        self.setFixedHeight(r.height())
        self.resize(r.width(), r.height())
        self.move(r.x(), r.y())

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        rect = QRectF(0, 0, self.width(), self.height())
        m = getattr(self, '_morph', 0.0)
        if m > 0.001:
            lerp = lambda a_, b_: a_ + (b_ - a_) * m
            rr = lerp(CARD_RADIUS, rect.height() / 2)
            r, g, b = getattr(self, "card_color", CARD_DEFAULT_COLOR)
            fill = QColor(round(lerp(r, 8)), round(lerp(g, 8)), round(lerp(b, 10)), round(lerp(238, 246)))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawPath(rounded_path(rect, rr, rr, rr, rr))
            tint = QColor(r, g, b).lighter(230)
            border = QColor(round(lerp(255, tint.red())), round(lerp(255, tint.green())), round(lerp(255, tint.blue())), round(lerp(26, 110)))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(border, lerp(1.0, 1.2)))
            painter.drawPath(rounded_path(rect.adjusted(0.6, 0.6, -0.6, -0.6), rr, rr, rr, rr))
            painter.end()
            super().paintEvent(event)
            return
        fl = getattr(self, 'flush', None) or {}
        rad = lambda *sides: 0 if any(fl.get(s) for s in sides) else CARD_RADIUS
        path = rounded_path(rect, rad('t', 'l'), rad('t', 'r'), rad('b', 'r'), rad('b', 'l'))

        r, g, b = getattr(self, "card_color", CARD_DEFAULT_COLOR)
        painter.save()
        painter.setClipPath(path)
        painter.fillRect(self.rect(), QColor(r, g, b, 238))

        painter.restore()

        painter.setPen(QColor(255, 255, 255, 26))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if getattr(self, 'move_mode', False):
            pen = QPen(QColor(255, 255, 255, 190), 1.5, Qt.PenStyle.DashLine)
            painter.setPen(pen)
        painter.drawPath(rounded_path(rect.adjusted(0.5, 0.5, -0.5, -0.5), rad('t', 'l'), rad('t', 'r'), rad('b', 'r'), rad('b', 'l')))
        painter.end()

        super().paintEvent(event)

    def set_default_art(self):
        pix = QPixmap(ART_SIZE, ART_SIZE)
        pix.fill(QColor(25, 28, 38))
        self.lbl_art.setPixmap(self.get_rounded_pixmap(pix))

    def get_rounded_pixmap(self, src_pixmap, size=None, radius=7):
        size = size or ART_SIZE
        scaled = src_pixmap.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
        rounded = QPixmap(size, size)
        rounded.fill(Qt.GlobalColor.transparent)

        painter = QPainter(rounded)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(0, 0, size, size, radius, radius)
        painter.setClipPath(path)
        painter.drawPixmap(0, 0, scaled)
        painter.end()
        return rounded

    def enforce_topmost(self):
        if not self.state.has_track or not self.state.is_playing:
            return
        if not is_window_truly_visible(self):
            return
        try:
            hwnd = int(self.winId())
            apply_overlay_window_styles(hwnd, click_through=not getattr(self, 'move_mode', False))
        except Exception:
            pass

    def check_status(self):
        truly_visible = is_window_truly_visible(self)

        # Captura de áudio (detector de voz) só quando é útil: música sem timing real, tocando
        det = getattr(self.state, 'voice_detector', None)
        if det is not None:
            want = bool(self.state.has_track and self.state.is_playing and self.state.lyrics and getattr(self.state, 'sync_mode', 'estimate') == 'estimate')
            if det.enabled != want:
                det.enabled = want
        self._fit_ticks = getattr(self, '_fit_ticks', 0) + 1
        if self._fit_ticks % 40 == 0 and not getattr(self, 'move_mode', False) and not getattr(self, '_morphing', False):
            self.apply_saved_position()

        if getattr(self, 'move_mode', False):
            if not truly_visible:
                self.show_window()
            return


        if self.state.has_track:
            if self.state.is_timed_out():
                self.state.has_track = False
                if truly_visible:
                    log_debug("[UI] Ocultando widget por inatividade (timeout 10s)")
                    self.hide_window()
                return

            if self.state.is_playing:
                if not truly_visible:
                    log_debug("[UI] Exibindo widget (reprodução ativa)")
                    self.show_window()
                self.enforce_topmost()
            else:
                if truly_visible:
                    log_debug("[UI] Ocultando widget (reprodução pausada)")
                    self.hide_window()
        else:
            if truly_visible:
                log_debug("[UI] Ocultando widget (sem faixa ativa)")
                self.hide_window()

    def on_artwork_loaded(self, img_bytes):
        pix = QPixmap()
        if pix.loadFromData(img_bytes):
            self._art_src = pix
            self.apply_art_style()
            self.card_color = self.card_color_from_art(pix)
            self.update()

    @staticmethod
    def card_color_from_art(pix):
        """Cor média da capa, escurecida, para o fundo do cartão."""
        c = pix.toImage().scaled(1, 1, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation).pixelColor(0, 0)
        h, s, v, _ = c.getHsv()
        return QColor.fromHsv(max(h, 0), min(int(s * 0.85), 190), 58).getRgb()[:3]

    def on_stop_playback(self):
        log_debug("[UI] Sinal de parada recebido.")
        self.state.has_track = False
        self.state.is_playing = False
        self.hide_window()

    def trigger_artwork_download(self, url):
        if url and url != self.current_art_url:
            self.current_art_url = url
            def fetch():
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req, timeout=3) as resp:
                        GLOBAL_SIGNALS.artwork_loaded.emit(resp.read())
                except Exception:
                    pass
            threading.Thread(target=fetch, daemon=True).start()

    def on_render_tick(self):
        if not self.state.has_track or not self.state.is_playing:
            return
        if not is_window_truly_visible(self):
            return

        l1, l2, prog, is_card = self.state.get_display_state()
        self.karaoke_widget.sync_mode = getattr(self.state, "sync_mode", "estimate")
        if getattr(self, 'island', False):
            self.fit_island_width()
        # Preenchimento da 2a linha só quando ela é a tradução do verso atual (ou card/nota simétrica)
        is_trans = bool(getattr(self.state, "line2_is_translation", False) or (is_card and getattr(self.state, "translate_enabled", False)))
        next_glow = None
        if not (is_card or is_trans or self.karaoke_widget.sync_mode == "word"):
            next_glow = self.state.next_verse_progress()
        self.karaoke_widget.set_state(l1, l2, prog, is_card, is_trans, next_glow)
        self.karaoke_widget.keep_animating()

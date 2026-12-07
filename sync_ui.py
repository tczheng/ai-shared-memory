"""Desktop status window, manual refresh and export import for the shared memory collector."""
from datetime import datetime
from pathlib import Path
import json
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, filedialog, simpledialog, font as tkfont
import urllib.parse
import webbrowser

import platform_support as plat
import distill
import projects

# Semantic UI/UX Pro Max design tokens (Minimalism & Swiss / Apple Desktop Utility, WCAG AA >= 4.5:1)
THEME = {
    'bg': '#F8FAFC',
    'surface': '#FFFFFF',
    'surface_alt': '#F1F5F9',
    'border': '#CBD5E1',
    'border_subtle': '#E2E8F0',
    'text': '#0F172A',
    'text_secondary': '#334155',
    'muted': '#475569',
    'primary': '#1D4ED8',
    'primary_hover': '#1E40AF',
    'primary_disabled': '#94A3B8',
    'primary_soft': '#EFF6FF',
    'primary_text': '#1E3A8A',
    'accents': ('#1D4ED8', '#0284C7', '#059669', '#D97706'),
    'states': {
        'ok': {'bg': '#ECFDF5', 'border': '#A7F3D0', 'fg': '#065F46', 'dot': '#10B981'},
        'busy': {'bg': '#EFF6FF', 'border': '#BFDBFE', 'fg': '#1E40AF', 'dot': '#2563EB'},
        'warn': {'bg': '#FFFBEB', 'border': '#FDE68A', 'fg': '#92400E', 'dot': '#D97706'},
        'error': {'bg': '#FEF2F2', 'border': '#FECACA', 'fg': '#991B1B', 'dot': '#DC2626'},
        'idle': {'bg': '#F1F5F9', 'border': '#CBD5E1', 'fg': '#334155', 'dot': '#64748B'},
    },
}

EXPORT_GUIDE = '''ChatGPT 的聊天保存在 OpenAI 的服务器上，需要先用官方的“导出数据”功能取回。

导出 ChatGPT
1. 在浏览器打开 chatgpt.com 并登录，点头像打开菜单，进入“设置”（Settings）。
2. 打开“数据管理”（Data controls），在“导出数据”（Export data）一项点“导出”，再点“确认导出”。
3. 等 OpenAI 发来邮件，点邮件里的下载链接，得到一个 ZIP 文件。
   邮件通常很快到，官方说明最长可能需要 7 天。链接收到后 24 小时内有效，下载时要登录同一个账号。
   Business、Enterprise 这类团队工作区不提供自助导出。

导出 Claude
在 claude.ai 或 Claude 桌面版的“设置 → 隐私”（Settings → Privacy）中点“导出数据”，同样通过邮件得到 ZIP。

交给本工具
ZIP 留在“下载”文件夹即可，下次同步时自动识别，不需要解压。
也可以放进共享文件夹的 imports 目录，或用下面的按钮直接选择。
已经解压的文件夹同样可以选择。以后重新导出，新内容会自动合并。'''

CLOUD_GUIDE = '''云端 Devin 运行在远程服务器上，读不到这台电脑里的文件，所以需要你把背景交给它。

方法一：点“显示摘要文件”，把 devin-digest.md 拖进 Devin 的对话框作为附件。
摘要包含共用背景、项目状态、各软件的会话目录和最近的用户消息，体积控制在 60 KB 以内。

方法二：在 Devin 对话里让它连接这台电脑，然后读取本机聊天档案。
这样它能看到会话原文，适合需要查细节的任务。

在本机运行的 Devin Local、Google Antigravity、Codex、WorkBuddy 不需要这一步，会自动通过全局规则入口读取。'''


def _draw_brand_emblem(canvas, size=38):
    """Draw a crisp geometric layered-sync icon on a Tk Canvas (vector-only, zero emojis)."""
    canvas.delete('all')
    pad = 2
    r = 9
    x0, y0, x1, y1 = pad, pad, size - pad, size - pad
    bg = THEME['primary']
    # Rounded square background via overlapping shapes
    canvas.create_rectangle(x0 + r, y0, x1 - r, y1, fill=bg, outline=bg)
    canvas.create_rectangle(x0, y0 + r, x1, y1 - r, fill=bg, outline=bg)
    for cx, cy in ((x0 + r, y0 + r), (x1 - r, y0 + r), (x0 + r, y1 - r), (x1 - r, y1 - r)):
        canvas.create_oval(cx - r, cy - r, cx + r, cy + r, fill=bg, outline=bg)
    # Three stacked isometric memory planes in white
    mid = size / 2
    canvas.create_polygon(mid, 9, size - 9, 14, mid, 19, 9, 14, fill='#FFFFFF', outline='#FFFFFF')
    canvas.create_line(9, 19, mid, 24, size - 9, 19, fill='#DBEAFE', width=2, capstyle='round', joinstyle='round')
    canvas.create_line(9, 24, mid, 29, size - 9, 24, fill='#93C5FD', width=2, capstyle='round', joinstyle='round')


class SyncWindow:
    INTERVAL = 60
    SEARCH_PLACEHOLDER = '输入关键词回车，在网页档案中快速检索…'

    def __init__(self, window, hub, local, sync_action, config=None, save_config=None, autorun=True):
        self.window, self.hub, self.local = window, Path(hub), Path(local)
        self.sync_action = sync_action
        self.config = config if config is not None else {}
        self.save_config = save_config or (lambda: None)
        self.results = queue.Queue()
        self.busy = False
        self.closing = False
        self.rerun = False
        self.next_due = None
        self.timer = None
        self.ticks = 0
        self.last_report = None
        self.last_error = None
        self.pending_import = None
        self.status = tk.StringVar(value='准备同步')
        self.schedule = tk.StringVar(value='每 60 秒自动同步 · 支持手动刷新')
        self.completed = tk.StringVar(value='尚未完成首次同步')
        self.metrics = [tk.StringVar(value='—') for _ in range(4)]
        self.distill_results = queue.Queue()
        self.distill_events = queue.Queue()
        self.distilling = False
        self.distill_started_at = None
        self.distill_state = {
            'tone': 'idle',
            'active': False,
            'headline': '点击右侧“立即提炼”可分析范围内的新增对话',
            'subline': '每台电脑提炼过的会话会自动记录快照，其他设备不会重复消耗额度。',
            'percent': 0.0,
            'elapsed': '',
        }
        self.context_fill = None
        self.context_progress = None
        self.detail = tk.StringVar(value='等待首次同步结果。')
        self.search_var = tk.StringVar()
        self._placeholder_active = False
        self.row_apps = {}
        self.background = tk.BooleanVar(value=bool(self.config.get('background', True)))
        self._build()
        saved = self.local / 'bridge-status.json'
        if saved.exists():
            try:
                self.render(json.loads(saved.read_text(encoding='utf-8')))
                self._set_state_badge('idle', '已载入上次结果')
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pass
        self.window.protocol('WM_DELETE_WINDOW', self.close)
        shortcut = '<Command-r>' if plat.IS_MAC else '<Control-r>'
        self.window.bind(shortcut, lambda _e: self.request_sync())
        if plat.IS_MAC:
            self.window.createcommand('::tk::mac::ReopenApplication', self.show)
            self.window.createcommand('::tk::mac::Quit', self.quit)
        self.timer = self.window.after(200, self.tick)
        if autorun:
            self.request_sync()

    def _configure_styles(self):
        w = self.window
        family, size = plat.ui_font()
        self.family, self.size = family, size
        w.configure(bg=THEME['bg'])
        style = ttk.Style(w)
        style.theme_use('clam')
        style.configure('.', font=(family, size), background=THEME['bg'], foreground=THEME['text'])
        style.configure('TFrame', background=THEME['bg'])
        style.configure('Surface.TFrame', background=THEME['surface'])
        style.configure('TLabel', background=THEME['bg'], foreground=THEME['text'])
        style.configure('Title.TLabel', font=(family, size + 8, 'bold'), foreground=THEME['text'])
        style.configure('Subtitle.TLabel', font=(family, max(9, size - 1)), foreground=THEME['muted'])
        style.configure('Muted.TLabel', foreground=THEME['muted'])
        style.configure('Section.TLabel', font=(family, size, 'bold'), foreground=THEME['text_secondary'])
        style.configure('TCheckbutton', background=THEME['bg'], foreground=THEME['text_secondary'])
        style.map('TCheckbutton', background=[('active', THEME['bg'])])
        style.configure('TRadiobutton', background=THEME['bg'], foreground=THEME['text'])
        style.map('TRadiobutton', background=[('active', THEME['bg'])])
        style.configure('TEntry', fieldbackground=THEME['surface'], foreground=THEME['text'],
                        bordercolor=THEME['border'], lightcolor=THEME['border'], darkcolor=THEME['border'], padding=(8, 6))
        style.map('TEntry', bordercolor=[('focus', THEME['primary'])], lightcolor=[('focus', THEME['primary'])])
        style.configure('TButton', padding=(13, 7), background=THEME['surface'], foreground=THEME['text'],
                        bordercolor=THEME['border'], lightcolor=THEME['surface'], darkcolor=THEME['surface'],
                        relief='solid', borderwidth=1)
        style.map('TButton',
                  background=[('active', THEME['surface_alt']), ('pressed', THEME['border_subtle']),
                              ('disabled', THEME['surface_alt'])],
                  foreground=[('disabled', THEME['primary_disabled'])],
                  bordercolor=[('focus', THEME['primary']), ('active', THEME['border'])])
        style.configure('Primary.TButton', padding=(16, 7), background=THEME['primary'], foreground='#FFFFFF',
                        bordercolor=THEME['primary'], lightcolor=THEME['primary'], darkcolor=THEME['primary'],
                        font=(family, size, 'bold'))
        style.map('Primary.TButton',
                  background=[('disabled', THEME['primary_disabled']), ('pressed', THEME['primary_hover']),
                              ('active', THEME['primary_hover'])],
                  foreground=[('disabled', '#F8FAFC'), ('!disabled', '#FFFFFF')],
                  bordercolor=[('disabled', THEME['primary_disabled']), ('active', THEME['primary_hover'])])
        style.configure('AccentSoft.TButton', padding=(13, 7), background=THEME['primary_soft'],
                        foreground=THEME['primary_text'], bordercolor='#BFDBFE',
                        lightcolor=THEME['primary_soft'], darkcolor=THEME['primary_soft'])
        style.map('AccentSoft.TButton',
                  background=[('active', '#DBEAFE'), ('pressed', '#BFDBFE')])
        row_h = tkfont.Font(family=family, size=size).metrics('linespace') + 12
        style.configure('Treeview', rowheight=row_h, background=THEME['surface'],
                        fieldbackground=THEME['surface'], foreground=THEME['text'], borderwidth=0)
        style.map('Treeview',
                  background=[('selected', THEME['primary_soft'])],
                  foreground=[('selected', THEME['primary_text'])])
        style.configure('Treeview.Heading', background=THEME['surface_alt'], foreground=THEME['text_secondary'],
                        font=(family, max(9, size - 1), 'bold'), padding=(10, 8), borderwidth=0, relief='flat')
        style.map('Treeview.Heading', background=[('active', THEME['border_subtle'])])
        style.configure('Horizontal.TProgressbar', background=THEME['primary'],
                        troughcolor=THEME['border_subtle'], borderwidth=0, thickness=5)
        style.configure('Distill.Horizontal.TProgressbar', background=THEME['primary'],
                        troughcolor='#DBEAFE', borderwidth=0, thickness=7)
        style.configure('DistillDone.Horizontal.TProgressbar', background='#10B981',
                        troughcolor='#D1FAE5', borderwidth=0, thickness=7)
        style.configure('DistillError.Horizontal.TProgressbar', background='#DC2626',
                        troughcolor='#FEE2E2', borderwidth=0, thickness=7)

    def _build(self):
        w = self.window
        self._configure_styles()
        family, size = self.family, self.size
        w.title('AI 记忆同步 · ' + plat.VERSION)

        body = ttk.Frame(w, padding=(24, 18))
        body.pack(fill='both', expand=True)

        # 1. Top Header Bar
        header = ttk.Frame(body)
        header.pack(fill='x')
        brand_left = ttk.Frame(header)
        brand_left.pack(side='left', fill='x', expand=True)
        logo = tk.Canvas(brand_left, width=38, height=38, bg=THEME['bg'], highlightthickness=0, bd=0)
        logo.pack(side='left', padx=(0, 12))
        _draw_brand_emblem(logo, 38)
        title_box = ttk.Frame(brand_left)
        title_box.pack(side='left', fill='x')
        title_line = ttk.Frame(title_box)
        title_line.pack(anchor='w')
        ttk.Label(title_line, text='AI 记忆同步', style='Title.TLabel').pack(side='left')
        ver_badge = tk.Label(title_line, text=f'v{plat.VERSION}', bg=THEME['primary_soft'], fg=THEME['primary_text'],
                             font=(family, max(9, size - 2), 'bold'), padx=7, pady=1)
        ver_badge.pack(side='left', padx=(8, 0))
        ttk.Label(title_box, text='汇总本机与跨平台 AI 对话（含 Antigravity），通过 Google Drive 双向同步记忆与项目状态',
                  style='Subtitle.TLabel').pack(anchor='w', pady=(2, 0))

        header_right = ttk.Frame(header)
        header_right.pack(side='right')
        self.refresh = ttk.Button(header_right, text='立即同步', style='Primary.TButton',
                                  command=self.request_sync, cursor='hand2')
        self.refresh.pack(side='right')

        # Status Pill
        self.badge_frame = tk.Frame(header_right, bg=THEME['states']['idle']['bg'],
                                    highlightbackground=THEME['states']['idle']['border'],
                                    highlightthickness=1, padx=10, pady=5)
        self.badge_frame.pack(side='right', padx=(0, 10))
        self.badge_dot = tk.Canvas(self.badge_frame, width=10, height=10,
                                   bg=THEME['states']['idle']['bg'], highlightthickness=0, bd=0)
        self.badge_dot.pack(side='left', padx=(0, 6))
        self.badge_label = tk.Label(self.badge_frame, textvariable=self.status,
                                    bg=THEME['states']['idle']['bg'], fg=THEME['states']['idle']['fg'],
                                    font=(family, max(9, size - 1), 'bold'))
        self.badge_label.pack(side='left')
        self._set_state_badge('idle', self.status.get())

        # 2. Progress & Schedule Meta Strip
        self.progress = ttk.Progressbar(body, mode='indeterminate', length=150)
        self.progress.pack(fill='x', pady=(14, 6))
        meta_row = ttk.Frame(body)
        meta_row.pack(fill='x')
        ttk.Label(meta_row, textvariable=self.completed, style='Subtitle.TLabel').pack(side='left')
        ttk.Label(meta_row, textvariable=self.schedule, style='Subtitle.TLabel').pack(side='right')

        # 3. 4-Card KPI Strip
        cards = ttk.Frame(body)
        cards.pack(fill='x', pady=(12, 12))
        card_defs = (
            ('已连接设备', 'Google Drive 跨端汇总', None),
            ('合并后总会话', '跨设备按会话 ID 去重', lambda _e: self.open_archive()),
            ('本机记忆入口', '全局规则自动注入数量', lambda _e: self.show_details()),
            ('待确认的提炼', '点击管理背景与项目状态', lambda _e: self.show_context()),
        )
        for i, (label, subhint, handler) in enumerate(card_defs):
            cursor = 'hand2' if handler else ''
            outer = tk.Frame(cards, bg=THEME['surface'], highlightbackground=THEME['border_subtle'],
                             highlightthickness=1, cursor=cursor)
            outer.pack(side='left', fill='x', expand=True, padx=(0 if i == 0 else 10, 0))
            stripe = tk.Frame(outer, bg=THEME['accents'][i], height=3)
            stripe.pack(fill='x')
            inner = tk.Frame(outer, bg=THEME['surface'], padx=16, pady=10, cursor=cursor)
            inner.pack(fill='both', expand=True)
            val_lbl = tk.Label(inner, textvariable=self.metrics[i], bg=THEME['surface'], fg=THEME['text'],
                               font=(family, size + 10, 'bold'), cursor=cursor)
            val_lbl.pack(anchor='w')
            title_lbl = tk.Label(inner, text=label, bg=THEME['surface'], fg=THEME['text_secondary'],
                                 font=(family, size, 'bold'), cursor=cursor)
            title_lbl.pack(anchor='w', pady=(1, 0))
            hint_lbl = tk.Label(inner, text=subhint, bg=THEME['surface'], fg=THEME['muted'],
                                font=(family, max(9, size - 2)), cursor=cursor)
            hint_lbl.pack(anchor='w')
            if handler:
                for widget in (outer, inner, val_lbl, title_lbl, hint_lbl):
                    widget.bind('<Button-1>', handler)

        # 4. Inline Quick Archive Search Bar
        search_bar = ttk.Frame(body)
        search_bar.pack(fill='x', pady=(0, 8))
        ttk.Label(search_bar, text='数据源与档案检索', style='Section.TLabel').pack(side='left')
        ttk.Label(search_bar, text='（双击表格行可按软件筛选查看）', style='Subtitle.TLabel').pack(side='left', padx=(6, 0))
        ttk.Button(search_bar, text='查看全部档案', style='AccentSoft.TButton',
                   command=self.open_archive, cursor='hand2').pack(side='right')
        ttk.Button(search_bar, text='检索', command=self._run_quick_search, cursor='hand2').pack(side='right', padx=(6, 8))
        self.search_entry = ttk.Entry(search_bar, textvariable=self.search_var, width=32)
        self.search_entry.pack(side='right')
        self._install_search_placeholder()
        self.search_entry.bind('<Return>', lambda _e: self._run_quick_search())

        # 5. Bordered Data Sources Table
        table_card = tk.Frame(body, bg=THEME['surface'], highlightbackground=THEME['border'], highlightthickness=1)
        table_card.pack(fill='x')
        self.table = ttk.Treeview(table_card, columns=('app', 'count', 'merged', 'state'),
                                  show='headings', height=8, selectmode='browse')
        columns = [
            ('app', '软件 / 数据来源', 175, 'w'),
            ('count', '本机会话', 90, 'center'),
            ('merged', '跨端总计', 90, 'center'),
            ('state', '背景读取与跨平台接入状态', 525, 'w'),
        ]
        for name, label, width, anchor in columns:
            self.table.heading(name, text=label)
            self.table.column(name, width=width, anchor=anchor, stretch=(name == 'state'))
        self.table.tag_configure('even', background=THEME['surface'], foreground=THEME['text'])
        self.table.tag_configure('odd', background='#F8FAFC', foreground=THEME['text'])
        self.table.tag_configure('muted_even', background=THEME['surface'], foreground=THEME['muted'])
        self.table.tag_configure('muted_odd', background='#F8FAFC', foreground=THEME['muted'])
        self.table.pack(side='left', fill='x', expand=True)
        self.table.bind('<Double-1>', self._on_row_double_click)
        self.render_rows({}, [], {}, {})

        # 6. Semantic Notice Callout Card (fixed height prevents layout shift)
        self.notice_frame = tk.Frame(body, bg=THEME['surface_alt'], highlightbackground=THEME['border_subtle'],
                                     highlightthickness=1, padx=14, pady=8)
        self.notice_frame.pack(fill='x', pady=(10, 8))
        self.detail_label = tk.Label(self.notice_frame, textvariable=self.detail, wraplength=860,
                                     fg=THEME['text_secondary'], bg=THEME['surface_alt'], height=2,
                                     justify='left', anchor='nw', font=(family, max(9, size - 1)))
        self.detail_label.pack(fill='x')

        # 7. Shared Folder Path Row
        path_row = ttk.Frame(body)
        path_row.pack(fill='x', pady=(0, 10))
        ttk.Label(path_row, text='Google Drive 共享目录', style='Muted.TLabel').pack(side='left', padx=(0, 8))
        folder = ttk.Entry(path_row)
        folder.insert(0, str(self.hub))
        folder.configure(state='readonly')
        folder.pack(side='left', fill='x', expand=True)
        ttk.Button(path_row, text='打开共享目录', command=lambda: self.open_path(self.hub),
                   cursor='hand2').pack(side='left', padx=(8, 0))

        # 8. Grouped Action Bar & Background Toggle
        actions = ttk.Frame(body)
        actions.pack(fill='x')
        ttk.Button(actions, text='背景与项目…', style='AccentSoft.TButton',
                   command=self.show_context, cursor='hand2').pack(side='left')
        ttk.Button(actions, text='导入导出包…', command=self.show_import,
                   cursor='hand2').pack(side='left', padx=(8, 0))
        ttk.Button(actions, text='云端 Devin 摘要', command=self.show_cloud,
                   cursor='hand2').pack(side='left', padx=(8, 0))
        ttk.Button(actions, text='详细状态', command=self.show_details,
                   cursor='hand2').pack(side='left', padx=(8, 0))

        ttk.Button(actions, text='退出', command=self.quit, cursor='hand2').pack(side='right')
        ttk.Checkbutton(actions, text='关闭窗口后继续后台同步', variable=self.background,
                        command=self.toggle_background).pack(side='right', padx=(0, 14))

        w.update_idletasks()
        available = w.winfo_screenheight() - 100
        rows = 8
        while w.winfo_reqheight() > available and rows > 4:
            rows -= 1
            self.table.configure(height=rows)
            w.update_idletasks()
        if rows < 8:
            bar = ttk.Scrollbar(table_card, orient='vertical', command=self.table.yview)
            self.table.configure(yscrollcommand=bar.set)
            bar.pack(side='right', fill='y')
        width, height = max(960, w.winfo_reqwidth()), w.winfo_reqheight()
        w.geometry(f'{width}x{height}')
        w.minsize(920, height)

    def _install_search_placeholder(self):
        def on_focus_in(_e):
            if self._placeholder_active:
                self._placeholder_active = False
                self.search_var.set('')
                self.search_entry.configure(foreground=THEME['text'])

        def on_focus_out(_e):
            if not self.search_var.get().strip():
                self._placeholder_active = True
                self.search_var.set(self.SEARCH_PLACEHOLDER)
                self.search_entry.configure(foreground=THEME['muted'])

        self.search_entry.bind('<FocusIn>', on_focus_in)
        self.search_entry.bind('<FocusOut>', on_focus_out)
        on_focus_out(None)

    def _run_quick_search(self):
        query = '' if self._placeholder_active else self.search_var.get().strip()
        self.open_archive(query=query)

    def _on_row_double_click(self, _event=None):
        selected = self.table.selection()
        if not selected:
            return
        app_filter = self.row_apps.get(selected[0], '')
        self.open_archive(app=app_filter)

    def open_archive(self, query='', app=''):
        index_path = self.local / 'shared-view/index.html'
        if not index_path.exists():
            messagebox.showinfo('暂未生成', '请先完成一次同步。', parent=self.window)
            return
        uri = index_path.resolve().as_uri()
        params = {}
        if query:
            params['q'] = query
        if app:
            params['app'] = app
        if params:
            uri += '?' + urllib.parse.urlencode(params)
        webbrowser.open(uri)

    def _set_state_badge(self, kind, text):
        palette = THEME['states'].get(kind, THEME['states']['idle'])
        self.status.set(text)
        self.badge_frame.configure(bg=palette['bg'], highlightbackground=palette['border'])
        self.badge_label.configure(bg=palette['bg'], fg=palette['fg'])
        self.badge_dot.configure(bg=palette['bg'])
        self.badge_dot.delete('all')
        if kind == 'busy':
            self.badge_dot.create_oval(1, 1, 9, 9, outline=palette['dot'], width=2)
        else:
            self.badge_dot.create_oval(2, 2, 8, 8, fill=palette['dot'], outline=palette['dot'])

    def _set_notice_tone(self, kind):
        if kind == 'error':
            bg, border, fg = THEME['states']['error']['bg'], THEME['states']['error']['border'], THEME['states']['error']['fg']
        elif kind == 'warn':
            bg, border, fg = THEME['states']['warn']['bg'], THEME['states']['warn']['border'], THEME['states']['warn']['fg']
        else:
            bg, border, fg = THEME['surface_alt'], THEME['border_subtle'], THEME['text_secondary']
        self.notice_frame.configure(bg=bg, highlightbackground=border)
        self.detail_label.configure(bg=bg, fg=fg)

    def render_rows(self, counts, entries, exports, merged):
        def entry(marker, name):
            return any(marker in p and name in p for p in entries)

        def export_row(title, key, app, filter_label):
            mine, total = exports.get(key, 0), merged.get(app, 0)
            sources = [s for s in exports.get('sources', []) if s.get('counts', {}).get(app)]
            failed = [s for s in exports.get('sources', []) if s.get('state') in ('error', 'empty')]
            if mine:
                state = f'本机已导入（来自 {len(sources)} 个导出包）' if sources else '本机已导入'
                if total > mine:
                    state += f' · 跨设备合并共 {total} 个'
            elif total:
                state = f'本机未导入 · 其他设备已同步 {total} 个会话'
            elif failed and key == 'chatgpt':
                state = '发现导出包但读取失败，请点击下方“详细状态”排查'
            else:
                state = '尚未发现导出包，点击“导入导出包…”查看获取方式'
            active = bool(mine or total)
            return title, mine, total, state, filter_label, active

        def local_row(title, app_key, has_entry, active_desc, idle_desc, filter_label=None):
            mine = counts.get(app_key, 0)
            total = merged.get(app_key, mine)
            if has_entry:
                state = active_desc
            elif total and not mine:
                state = f'本机未检测到会话 · 其他设备已同步 {total} 个会话'
            else:
                state = idle_desc
            active = bool(mine or total or has_entry)
            return title, mine, total, state, filter_label or title, active

        agy_entry = entry('.gemini', '.md')
        agy_local = counts.get('Antigravity', 0)
        agy_total = merged.get('Antigravity', agy_local)
        if agy_entry and (agy_local or agy_total):
            agy_state = '双向同步已就绪：采集本机对话并写入全局规则入口'
        elif agy_entry:
            agy_state = '全局规则入口已写入 · 等待产生新会话后自动归档'
        elif agy_local or agy_total:
            agy_state = '已归档跨端会话 · 全局规则入口等待写入'
        else:
            agy_state = '未检测到 Antigravity（首次打开生成 ~/.gemini 后自动接入）'

        rows = [
            ('Antigravity', agy_local, agy_total, agy_state, 'Antigravity', bool(agy_entry or agy_local or agy_total)),
            local_row('Codex', 'Codex', entry('.codex', 'AGENTS.md'),
                      '双向同步已就绪：采集本机会话并写入 AGENTS.md 入口',
                      '未检测到 Codex，或入口等待写入'),
            local_row('Devin', 'Devin', entry('.devin', 'shared-chat-archive.md'),
                      'Devin Local 入口已写入 · 云端 Devin 可用摘要文件',
                      '未检测到 Devin Desktop，云端会话可用摘要文件'),
            local_row('WorkBuddy', 'WorkBuddy', entry('.workbuddy', 'MEMORY.md'),
                      '双向同步已就绪：采集本机会话并写入 MEMORY.md 入口',
                      '未检测到 WorkBuddy，或入口等待写入'),
            export_row('ChatGPT 官方导出', 'chatgpt', 'ChatGPT export', 'ChatGPT（官方导出）'),
            local_row('Claude Cowork', 'Claude', False,
                      '采集本机会话 · 云端记忆待接入',
                      '采集本机会话 · 云端记忆待接入' if counts.get('Claude') or merged.get('Claude') else '未检测到本机 Claude 会话',
                      'Claude Cowork'),
            local_row('Grok Bot', 'Grok Bot', False,
                      '采集本机缓存 · 云端记忆待接入',
                      '采集本机缓存 · 云端记忆待接入' if counts.get('Grok Bot') or merged.get('Grok Bot') else '未检测到本机 Grok Bot 缓存'),
            export_row('Claude 官方导出', 'claude', 'Claude export', 'Claude（官方导出）'),
        ]
        self.row_apps.clear()
        self.table.delete(*self.table.get_children())
        for idx, (title, mine, total, state, filter_label, active) in enumerate(rows):
            parity = 'even' if idx % 2 == 0 else 'odd'
            tag = parity if active else f'muted_{parity}'
            iid = self.table.insert('', 'end', values=(title, mine, total, state), tags=(tag,))
            self.row_apps[iid] = filter_label

    def render(self, report):
        self.last_report = report
        errors, warnings = report.get('errors', []), report.get('warnings', [])
        waiting = report.get('distill', {}).get('pending', 0)
        if errors:
            self._set_state_badge('error', '整理完成 · 存在异常')
            self._set_notice_tone('error')
        elif warnings or waiting:
            self._set_state_badge('warn', '整理完成 · 有待办提示')
            self._set_notice_tone('warn')
        else:
            self._set_state_badge('ok', '跨端同步就绪')
            self._set_notice_tone('ok')
        try:
            when = datetime.fromisoformat(report['time']).strftime('%Y-%m-%d  %H:%M:%S')
        except (ValueError, KeyError):
            when = str(report.get('time', '未知'))
        self.completed.set('上次同步完成  ' + when + '（北京时间）')
        entries = report.get('reader_entries', [])
        for variable, value in zip(self.metrics, (
            report.get('devices', 0),
            report.get('conversations', 0),
            len(entries),
            waiting,
        )):
            variable.set(str(value))
        self.render_rows(report.get('local', {}), entries, report.get('exports', {}), report.get('by_app', {}))
        notes = list(warnings)
        if waiting:
            notes.insert(0, f'有 {waiting} 条共用背景与项目的更新建议待确认，可点击上方卡片或“背景与项目…”处理。')
        if errors:
            notes.append(f'本轮同步发现 {len(errors)} 项异常，请点击“详细状态”查看具体原因。')
        if len(notes) > 2:
            notes = notes[:2] + [f'另有 {len(notes) - 2} 项提示，请打开“详细状态”查看。']
        self.detail.set('\n'.join(notes) if notes else
                        '所有本机对话（含 Antigravity）与跨设备快照已自动合并，各端通过 Google Drive 保持同步。')

    def request_sync(self):
        if self.closing:
            return False
        if self.busy:
            self.rerun = True
            return False
        self.busy = True
        self.next_due = None
        self.refresh.configure(state='disabled', text='正在同步…')
        self._set_state_badge('busy', '正在读取并合并记录…')
        self.schedule.set('同步完成后重新开始 60 秒倒计时')
        self.progress.start(12)
        threading.Thread(target=self.worker, daemon=True).start()
        return True

    def worker(self):
        try:
            self.results.put((self.sync_action(), None))
        except Exception as error:
            self.results.put((None, f'{type(error).__name__}：{error}'))

    def tick(self):
        self.timer = None
        self.ticks += 1
        if self.ticks % 5 == 0:
            self.check_show_request()
        try:
            report, error = self.results.get_nowait()
        except queue.Empty:
            pass
        else:
            self.busy = False
            self.progress.stop()
            self.refresh.configure(state='normal', text='立即同步')
            if error:
                self._set_state_badge('error', '本轮同步未完成')
                self._set_notice_tone('error')
                self.detail.set('将自动重试，也可点击“立即同步”。' + error[:220])
                self.last_error = error
            else:
                self.last_error = None
                self.render(report)
                self.report_import(report)
                self.maybe_distill(report)
            self.next_due = time.monotonic() + self.INTERVAL
            if self.rerun and not self.closing:
                self.rerun = False
                self.request_sync()
        self.collect_distill()
        if self.closing:
            if not self.busy:
                self.window.destroy()
                return
        elif self.next_due is not None:
            remaining = max(0, int(self.next_due - time.monotonic() + 0.999))
            self.schedule.set(f'下次自动同步  {remaining} 秒')
            if remaining == 0:
                self.request_sync()
        self.timer = self.window.after(200, self.tick)

    def _elapsed_text(self):
        if self.distill_started_at is None:
            return ''
        sec = max(0, int(time.monotonic() - self.distill_started_at))
        return f'已耗时 {sec // 60:02d}:{sec % 60:02d}'

    def maybe_distill(self, report=None, force=False):
        """Start a background distillation when one is due, or when the user asks for it."""
        if self.distilling or self.closing:
            return False
        if not force and not distill.due((report or {}).get('distill', {})):
            return False
        while True:
            try:
                self.distill_events.get_nowait()
            except queue.Empty:
                break
        self.distilling = True
        self.distill_started_at = time.monotonic()
        self.distill_state.update({
            'tone': 'busy',
            'active': True,
            'headline': '正在扫描待提炼的新增对话…',
            'subline': '正在比对各台电脑的已处理记录，准备发送请求…',
            'percent': 5.0,
            'elapsed': '已耗时 00:00',
        })
        if not self.busy:
            self._set_state_badge('busy', '正在提炼对话记忆…')
        threading.Thread(target=self.distill_worker, daemon=True).start()
        self.refresh_context()
        self.refresh_distill_progress()
        return True

    def distill_worker(self):
        try:
            result = distill.run(self.hub, self.local, self.config, plat.machine_id(self.local),
                                 self.hub / 'profile.md', stop=lambda: self.closing,
                                 progress=lambda ev: self.distill_events.put(ev))
        except Exception as error:
            result = {'processed': 0, 'added': 0, 'written': 0, 'error': f'{type(error).__name__}：{error}'}
        self.distill_results.put(result)

    def collect_distill(self):
        batch_updated = False
        while True:
            try:
                ev = self.distill_events.get_nowait()
            except queue.Empty:
                break
            stage = ev.get('stage')
            total = max(0, int(ev.get('total') or 0))
            done = max(0, int(ev.get('done') or 0))
            bsize = max(0, int(ev.get('batch_size') or 0))
            engine = ev.get('engine') or '模型接口'
            if stage == 'start' and total > 0:
                self.distill_state.update({
                    'tone': 'busy',
                    'active': True,
                    'headline': f'共发现 {total} 个待提炼对话 · 正在连接 {engine}',
                    'subline': f'范围：最近 {ev.get("days", 90)} 天内有更新的会话，将自动分批提取背景与项目进展…',
                    'percent': 6.0,
                })
            elif stage == 'running':
                denom = max(1, total)
                pct = min(95.0, max(8.0, ((done + bsize * 0.35) / denom) * 100.0))
                parts = [f'已完成 {done} / {denom} 个对话（{int(pct)}%）']
                if ev.get('added'):
                     txt = f'已生成 {ev["added"]} 条更新'
                     if ev.get('written'):
                         txt += f'（自动写入 {ev["written"]} 条）'
                     parts.append(txt)
                if ev.get('title'):
                    parts.append(f'当前分析：{ev["title"]}')
                self.distill_state.update({
                    'tone': 'busy',
                    'active': True,
                    'headline': f'正在通过 {engine} 提炼第 {ev.get("batch", 1)} 批（本批 {bsize} 个对话）…',
                    'subline': ' · '.join(parts),
                    'percent': pct,
                })
            elif stage == 'batch_done':
                denom = max(1, total)
                pct = min(99.0, (done / denom) * 100.0)
                parts = [f'已完成 {done} / {denom} 个对话']
                if ev.get('added'):
                    parts.append(f'累计生成 {ev["added"]} 条更新'
                                 + (f'（已自动写入 {ev["written"]} 条）' if ev.get('written') else ''))
                self.distill_state.update({
                    'tone': 'busy',
                    'active': True,
                    'headline': f'第 {ev.get("batch", 1)} 批处理完成 · 正在准备下一批…',
                    'subline': ' · '.join(parts),
                    'percent': pct,
                })
                batch_updated = True

        if self.distilling:
            elapsed = self._elapsed_text()
            self.distill_state['elapsed'] = elapsed
            if not self.busy:
                done_hint = self.distill_state['headline'].split('·')[0].strip()[:22]
                self._set_state_badge('busy', f'{done_hint} ({elapsed.replace("已耗时 ", "")})')
            if batch_updated:
                self.metrics[3].set(str(len(distill.pending(self.local))))
                self.refresh_context()
            self.refresh_distill_progress()

        try:
            result = self.distill_results.get_nowait()
        except queue.Empty:
            return
        elapsed = self._elapsed_text().replace('已耗时 ', '') or '00:00'
        self.distilling = False
        self.metrics[3].set(str(len(distill.pending(self.local))))
        if result.get('error'):
            self.distill_state.update({
                'tone': 'error',
                'active': False,
                'headline': f'提炼未完成（耗时 {elapsed}）',
                'subline': result['error'][:220],
                'percent': 100.0,
                'elapsed': f'耗时 {elapsed}',
            })
            self._set_notice_tone('warn')
            self.detail.set('背景提炼未完成：' + result['error'][:200])
            if not self.busy and self.last_report:
                self._set_state_badge('warn', '整理完成 · 提炼未完成')
        elif result.get('total', 0) == 0 or (result.get('processed', 0) == 0 and not result.get('added')):
            days = result.get('days', distill.settings(self.config).get('days', 90))
            self.distill_state.update({
                'tone': 'ok',
                'active': False,
                'headline': f'检查完成（耗时 {elapsed}）：没有新的待提炼对话',
                'subline': f'最近 {days} 天内的对话均已处理完毕，无需重复调用模型。',
                'percent': 100.0,
                'elapsed': f'耗时 {elapsed}',
            })
            if not self.busy and self.last_report:
                self.render(self.last_report)
        else:
            proc = result.get('processed', 0)
            added = result.get('added', 0)
            written = result.get('written', 0)
            if written:
                sub = f'已自动写入 {written} 条更新并完成原文件备份，可点击下方“最近写入”核对内容。'
            elif added:
                sub = f'请在下方列表审阅这 {added} 条建议，选中后点击“接受所选”或“全部接受”。'
            else:
                sub = '已分析完新增会话，未发现需要写入长期背景或项目状态的新变动。'
            self.distill_state.update({
                'tone': 'ok',
                'active': False,
                'headline': f'提炼完成（耗时 {elapsed}）：共分析 {proc} 个对话，生成 {added} 条更新',
                'subline': sub,
                'percent': 100.0,
                'elapsed': f'耗时 {elapsed}',
            })
            if not self.busy and self.last_report:
                self.render(self.last_report)
        self.refresh_context()
        self.refresh_distill_progress()
        if result.get('written') or result.get('error') or result.get('processed'):
            self.request_sync()

    def refresh_context(self):
        if self.context_fill:
            try:
                self.context_fill()
            except tk.TclError:
                self.context_fill = None

    def refresh_distill_progress(self):
        if self.context_progress:
            try:
                self.context_progress()
            except tk.TclError:
                self.context_progress = None

    def check_show_request(self):
        request = self.local / 'show-request'
        if request.exists():
            try:
                request.unlink()
            except OSError:
                pass
            self.show()

    def show(self):
        self.window.deiconify()
        self.window.lift()
        self.window.focus_force()

    def toggle_background(self):
        self.config['background'] = bool(self.background.get())
        self.save_config()

    def close(self):
        """The window's close button: keep syncing in the background unless turned off."""
        if not self.background.get():
            self.quit()
            return
        if not self.config.get('background_notice'):
            hint = '点程序坞里的图标可以重新打开窗口。' if plat.IS_MAC else '再次双击 Start-sync.cmd 可以重新打开窗口。'
            messagebox.showinfo('已转入后台', '窗口关闭后，同步会在后台继续。\n' + hint
                                + '\n要完全停止，请点窗口里的“退出”。', parent=self.window)
            self.config['background_notice'] = True
            self.save_config()
        self.window.withdraw()

    def quit(self):
        self.closing = True
        if self.busy:
            self.show()
            self._set_state_badge('busy', '正在完成本轮写入，随后退出')
            self.schedule.set('已停止安排下一轮同步')
        else:
            if self.timer is not None:
                self.window.after_cancel(self.timer)
            self.window.destroy()

    def open_path(self, path):
        if not path.exists():
            messagebox.showinfo('暂未生成', '请先完成一次同步。', parent=self.window)
            return
        if path.is_dir():
            plat.open_path(path)
        else:
            webbrowser.open(path.resolve().as_uri())

    def text_popup(self, title, content, size='780x540'):
        popup = tk.Toplevel(self.window)
        popup.title(title)
        popup.geometry(f'{size}+{self.window.winfo_rootx() + 40}+{self.window.winfo_rooty() + 40}')
        popup.configure(bg=THEME['bg'])
        popup.transient(self.window)
        popup.bind('<Escape>', lambda _e: popup.destroy())

        outer = ttk.Frame(popup, padding=(20, 16))
        outer.pack(fill='both', expand=True)
        buttons = ttk.Frame(outer)
        buttons.pack(side='bottom', fill='x', pady=(12, 0))

        card = tk.Frame(outer, bg=THEME['surface'], highlightbackground=THEME['border'], highlightthickness=1)
        card.pack(fill='both', expand=True)
        bar = ttk.Scrollbar(card, orient='vertical')
        bar.pack(side='right', fill='y')
        text = tk.Text(card, wrap='word', padx=18, pady=16, font=(self.family, self.size),
                       bg=THEME['surface'], fg=THEME['text'], relief='flat', borderwidth=0,
                       spacing1=3, spacing3=3, yscrollcommand=bar.set)
        bar.configure(command=text.yview)
        text.pack(fill='both', expand=True)
        text.insert('1.0', content)
        text.configure(state='disabled')
        ttk.Button(buttons, text='关闭', command=popup.destroy, cursor='hand2').pack(side='right')
        return popup, buttons

    def show_import(self):
        popup, buttons = self.text_popup('导入 ChatGPT / Claude 导出包', EXPORT_GUIDE, '800x560')

        def choose(folder):
            if folder:
                picked = filedialog.askdirectory(title='选择已解压的导出文件夹', parent=popup)
            else:
                picked = filedialog.askopenfilename(
                    title='选择官方导出的 ZIP 文件', parent=popup,
                    filetypes=[('导出包', ('.zip', '.json')), ('所有文件', '*')])
            if not picked:
                return
            popup.destroy()
            self.add_export(picked)

        ttk.Button(buttons, text='选择 ZIP 文件…', style='Primary.TButton',
                   command=lambda: choose(False), cursor='hand2').pack(side='left')
        ttk.Button(buttons, text='选择已解压的文件夹…', command=lambda: choose(True),
                   cursor='hand2').pack(side='left', padx=8)

    def add_export(self, picked):
        path = str(Path(picked).resolve())
        extras = self.config.setdefault('extra_exports', [])
        if path not in extras:
            extras.append(path)
            self.save_config()
        self.pending_import = path
        self._set_state_badge('busy', '正在读取导出包…')
        self.request_sync()

    def report_import(self, report):
        """Tell the user what the export they just picked contained."""
        if not self.pending_import or self.rerun:
            return
        picked, self.pending_import = self.pending_import, None
        rows = [s for s in report.get('exports', {}).get('sources', [])
                if s.get('path') == picked or s.get('path', '').startswith(picked.rstrip('/\\') + '/')
                or s.get('path', '').startswith(picked.rstrip('/\\') + '\\')]
        names = {'ChatGPT export': 'ChatGPT', 'Claude export': 'Claude'}
        found = {}
        for row in rows:
            for app, count in row.get('counts', {}).items():
                found[app] = found.get(app, 0) + count
        if found:
            parts = '，'.join(f'{names.get(app, app)} {count} 个会话' for app, count in found.items())
            skipped = sum(row.get('skipped', 0) for row in rows)
            messagebox.showinfo('导入完成', f'已导入 {parts}。' + (f'\n有 {skipped} 个会话格式异常，已跳过。' if skipped else '')
                                + '\n现在可以在“查看全部档案”里浏览它们。', parent=self.window)
            return
        reason = next((row.get('error') for row in rows if row.get('error')), '')
        extras = self.config.get('extra_exports', [])
        if picked in extras:
            extras.remove(picked)
            self.save_config()
        messagebox.showwarning(
            '没有导入任何会话',
            '所选位置里没有找到可读取的聊天记录。\n'
            + (f'原因：{reason}\n' if reason else '官方导出包里应当有 conversations.json 或 conversations-000.json 这类文件。\n')
            + '请确认选择的是 ChatGPT 或 Claude 官方导出的 ZIP，或其解压后的文件夹。', parent=self.window)

    def show_cloud(self):
        popup, buttons = self.text_popup('给云端 Devin 的摘要', CLOUD_GUIDE, '740x420')
        digest = self.local / 'shared-view/devin-digest.md'

        def reveal():
            if digest.exists():
                plat.reveal(digest)
            else:
                messagebox.showinfo('暂未生成', '请先完成一次同步。', parent=popup)

        ttk.Button(buttons, text='在访达/资源管理器中定位摘要文件', style='Primary.TButton',
                   command=reveal, cursor='hand2').pack(side='left')

    def show_context(self):
        """Pending updates of the shared profile and the project files, with accept and reject."""
        popup = tk.Toplevel(self.window)
        popup.title('共用背景与项目状态')
        popup.geometry(f'920x620+{self.window.winfo_rootx() + 30}+{self.window.winfo_rooty() + 30}')
        popup.configure(bg=THEME['bg'])
        popup.transient(self.window)
        body = ttk.Frame(popup, padding=(20, 16))
        body.pack(fill='both', expand=True)

        summary = tk.StringVar()
        ttk.Label(body, textvariable=summary, wraplength=870, justify='left',
                  foreground=THEME['text_secondary']).pack(anchor='w')

        # Live Distillation Progress & Result Card
        prog_card = tk.Frame(body, bg=THEME['surface_alt'], highlightbackground=THEME['border_subtle'],
                             highlightthickness=1, padx=14, pady=10)
        prog_card.pack(fill='x', pady=(10, 0))
        prog_top = tk.Frame(prog_card, bg=THEME['surface_alt'])
        prog_top.pack(fill='x')
        prog_dot = tk.Canvas(prog_top, width=10, height=10, bg=THEME['surface_alt'],
                             highlightthickness=0, bd=0)
        prog_dot.pack(side='left', padx=(0, 7))
        prog_head_var = tk.StringVar()
        prog_head_lbl = tk.Label(prog_top, textvariable=prog_head_var, bg=THEME['surface_alt'],
                                 fg=THEME['text'], font=(self.family, self.size, 'bold'), anchor='w')
        prog_head_lbl.pack(side='left', fill='x', expand=True)
        prog_time_var = tk.StringVar()
        prog_time_lbl = tk.Label(prog_top, textvariable=prog_time_var, bg=THEME['surface_alt'],
                                 fg=THEME['muted'], font=(self.family, max(9, self.size - 1)))
        prog_time_lbl.pack(side='right')
        prog_bar = ttk.Progressbar(prog_card, style='Distill.Horizontal.TProgressbar',
                                   mode='determinate', maximum=100)
        prog_bar.pack(fill='x', pady=(7, 5))
        prog_sub_var = tk.StringVar()
        prog_sub_lbl = tk.Label(prog_card, textvariable=prog_sub_var, bg=THEME['surface_alt'],
                                fg=THEME['muted'], font=(self.family, max(9, self.size - 1)),
                                wraplength=845, justify='left', anchor='w')
        prog_sub_lbl.pack(fill='x')

        lower = ttk.Frame(body)
        lower.pack(side='bottom', fill='x', pady=(10, 0))
        upper = ttk.Frame(body)
        upper.pack(side='bottom', fill='x', pady=(10, 0))

        detail_card = tk.Frame(body, bg=THEME['surface'], highlightbackground=THEME['border'], highlightthickness=1)
        detail_card.pack(side='bottom', fill='x', pady=(10, 0))
        detail = tk.Text(detail_card, wrap='word', height=6, padx=12, pady=10,
                         bg=THEME['surface'], fg=THEME['text'], font=(self.family, self.size),
                         relief='flat', borderwidth=0)
        detail.pack(fill='x')

        tree_card = tk.Frame(body, bg=THEME['surface'], highlightbackground=THEME['border'], highlightthickness=1)
        tree_card.pack(fill='both', expand=True, pady=(10, 0))
        tree = ttk.Treeview(tree_card, columns=('where', 'text', 'source'), show='headings', selectmode='extended')
        for name, label, width in [('where', '写入位置', 195), ('text', '建议内容', 485), ('source', '来源会话', 190)]:
            tree.heading(name, text=label)
            tree.column(name, width=width, anchor='w', stretch=(name == 'text'))
        bar = ttk.Scrollbar(tree_card, orient='vertical', command=tree.yview)
        tree.configure(yscrollcommand=bar.set)
        tree.pack(side='left', fill='both', expand=True)
        bar.pack(side='right', fill='y')
        items = {}

        def show(text):
            detail.configure(state='normal')
            detail.delete('1.0', 'end')
            detail.insert('1.0', text)
            detail.configure(state='disabled')

        def fill():
            items.clear()
            tree.delete(*tree.get_children())
            for item in distill.pending(self.local):
                items[item['id']] = item
                sources = item.get('sources') or []
                source = f'{sources[0].get("app", "")} {sources[0].get("date", "")}' if sources else ''
                tree.insert('', 'end', iid=item['id'], values=(
                    projects.describe(item), item['text'].replace('\n', ' '), source))
            cfg = distill.settings(self.config)
            names = [p['name'] for p in projects.list_projects(self.hub)]
            if self.distilling:
                state = '正在提炼新对话…'
            elif not distill.configured(self.config, self.local):
                state = '自动提炼尚未设置，点“提炼设置…”选择引擎。'
            elif not cfg['enabled']:
                state = '自动提炼已关闭。'
            else:
                saved = distill.load(distill.folder(self.local) / 'status.json', {})
                state = ('上次提炼失败：' + saved['last_error']) if saved.get('last_error') else \
                    '自动提炼已启用' + ('，建议自动写入。' if cfg['auto_accept'] else '，建议需确认后写入。')
            summary.set(f'项目状态文件 {len(names)} 个' + (f'：{"、".join(names[:8])}' if names else '')
                        + f' · 待确认更新 {len(items)} 条 · {state}')
            show('选中一条建议可查看全文和依据。接受后才会写入共用背景或项目文件，写入前自动备份。'
                 if items else '目前没有待确认的更新建议。')

        def selected():
            return [iid for iid in tree.selection() if iid in items]

        def on_select(_event=None):
            chosen = selected()
            if not chosen:
                return
            item = items[chosen[-1]]
            kind = '整段替换' if item.get('section') in projects.REPLACED else '追加一条'
            lines = [f'写入位置：{projects.describe(item)}（{kind}）', '', item['text']]
            if item.get('reason'):
                lines += ['', '依据：' + item['reason']]
            for source in item.get('sources') or []:
                lines.append(f'来源：{source.get("app", "")} · {source.get("date", "")} · {source.get("title", "")}')
            show('\n'.join(lines))

        def decide(accept, everything=False):
            ids = set(items) if everything else set(selected())
            if not ids:
                messagebox.showinfo('请先选择', '请先在列表里选中要处理的建议。', parent=popup)
                return
            if accept:
                written, problems = distill.accept(self.hub, self.local, self.hub / 'profile.md', ids)
                if problems:
                    messagebox.showwarning('部分没有写入', '\n'.join(problems[:6]), parent=popup)
            else:
                distill.reject(self.local, ids)
            self.metrics[3].set(str(len(distill.pending(self.local))))
            fill()
            self.request_sync()

        def new_project():
            name = projects.safe_name(simpledialog.askstring('新建项目', '项目名称：', parent=popup) or '')
            if not name:
                return
            path = projects.folder(self.hub) / (name + '.md')
            if not path.exists():
                projects.ensure(self.hub)
                path.write_text(projects.template(name), encoding='utf-8')
                self.request_sync()
            fill()
            plat.open_path(path)

        def distill_now():
            if not distill.configured(self.config, self.local):
                self.show_distill_settings(popup)
            elif not self.maybe_distill(force=True):
                messagebox.showinfo('正在提炼', '提炼已经在进行，完成后这里会自动刷新。', parent=popup)

        def show_written():
            lines = []
            for item in distill.recent_writes(self.local):
                lines += [f'{str(item.get("settled", ""))[:16].replace("T", " ")} · {projects.describe(item)}',
                          item['text'], '']
            self.text_popup('最近写入的更新', '\n'.join(lines) or '还没有写入过更新。'
                            + '\n\n写入前的文件备份在 ' + str(distill.folder(self.local) / 'backups'))

        def closed():
            self.context_fill = None
            self.context_progress = None
            popup.destroy()

        tree.bind('<<TreeviewSelect>>', on_select)
        popup.bind('<Escape>', lambda _e: closed())
        ttk.Button(upper, text='接受所选', style='Primary.TButton',
                   command=lambda: decide(True), cursor='hand2').pack(side='left')
        ttk.Button(upper, text='拒绝所选', command=lambda: decide(False),
                   cursor='hand2').pack(side='left', padx=8)
        ttk.Button(upper, text='全部接受', command=lambda: decide(True, True),
                   cursor='hand2').pack(side='left')
        ttk.Button(upper, text='提炼设置…', command=lambda: self.show_distill_settings(popup),
                   cursor='hand2').pack(side='right')
        distill_btn = ttk.Button(upper, text='立即提炼', style='AccentSoft.TButton',
                                 command=distill_now, cursor='hand2')
        distill_btn.pack(side='right', padx=8)

        def update_progress_ui():
            st = self.distill_state
            tone = st.get('tone', 'idle')
            palette = THEME['states'].get(tone, THEME['states']['idle'])
            bg = THEME['surface_alt'] if tone == 'idle' else palette['bg']
            border = THEME['border_subtle'] if tone == 'idle' else palette['border']
            head_fg = THEME['text_secondary'] if tone == 'idle' else palette['fg']
            sub_fg = THEME['muted'] if tone in ('idle', 'busy') else palette['fg']

            prog_card.configure(bg=bg, highlightbackground=border)
            prog_top.configure(bg=bg)
            prog_dot.configure(bg=bg)
            prog_head_lbl.configure(bg=bg, fg=head_fg)
            prog_time_lbl.configure(bg=bg, fg=head_fg if st.get('active') else THEME['muted'])
            prog_sub_lbl.configure(bg=bg, fg=sub_fg)

            prog_dot.delete('all')
            if st.get('active'):
                # Subtle alternating pulse on the vector ring every tick
                fill_c = palette['dot'] if (self.ticks // 2) % 2 == 0 else bg
                prog_dot.create_oval(1, 1, 9, 9, fill=fill_c, outline=palette['dot'], width=2)
                bar_style = 'Distill.Horizontal.TProgressbar'
                distill_btn.configure(state='disabled', text='正在提炼…')
            else:
                prog_dot.create_oval(2, 2, 8, 8, fill=palette['dot'], outline=palette['dot'])
                bar_style = ('DistillError.Horizontal.TProgressbar' if tone == 'error'
                             else 'DistillDone.Horizontal.TProgressbar' if tone == 'ok'
                             else 'Distill.Horizontal.TProgressbar')
                distill_btn.configure(state='normal', text='立即提炼')

            prog_bar.configure(style=bar_style, value=float(st.get('percent') or 0.0))
            prog_head_var.set(st.get('headline', ''))
            prog_sub_var.set(st.get('subline', ''))
            prog_time_var.set(st.get('elapsed', ''))

        ttk.Button(lower, text='打开项目文件夹',
                   command=lambda: self.open_path(projects.folder(self.hub)), cursor='hand2').pack(side='left')
        ttk.Button(lower, text='打开共用背景',
                   command=lambda: plat.open_path(self.hub / 'profile.md'), cursor='hand2').pack(side='left', padx=8)
        ttk.Button(lower, text='新建项目…', command=new_project, cursor='hand2').pack(side='left')
        ttk.Button(lower, text='最近写入', command=show_written, cursor='hand2').pack(side='left', padx=8)
        ttk.Button(lower, text='关闭', command=closed, cursor='hand2').pack(side='right')
        popup.protocol('WM_DELETE_WINDOW', closed)
        self.context_fill = fill
        self.context_progress = update_progress_ui
        fill()
        update_progress_ui()
        return popup

    def show_distill_settings(self, parent=None):
        """Endpoint, model and key for automatic distillation."""
        popup = tk.Toplevel(self.window)
        popup.title('自动提炼设置')
        popup.configure(bg=THEME['bg'])
        popup.transient(parent or self.window)
        popup.bind('<Escape>', lambda _e: popup.destroy())
        body = ttk.Frame(popup, padding=(22, 18))
        body.pack(fill='both', expand=True)
        body.columnconfigure(1, weight=1)
        cfg = distill.settings(self.config)
        has_key = bool(distill.load_key(self.local))
        top = ttk.Frame(body)
        top.grid(row=0, column=0, columnspan=2, sticky='w', pady=(0, 14))
        ttk.Label(top, wraplength=580, justify='left', foreground=THEME['text_secondary'], text=(
            '启用后，工具会把新增对话（含 Antigravity、Codex、WorkBuddy、Devin 等）交给所选引擎，生成“共用背景”和“项目状态”更新。'
            '本机 Codex 使用已登录的 ChatGPT 订阅额度；API 接口按量付费，密钥只保存在本机，不进 Google Drive。')).pack(anchor='w')
        engine = tk.StringVar(value=cfg['engine'])
        ttk.Radiobutton(top, text='本机 Codex（复用 ChatGPT 订阅额度，推荐）', variable=engine, value='codex').pack(anchor='w', pady=(10, 2))
        ttk.Radiobutton(top, text='API 接口（OpenRouter 等 OpenAI 兼容接口，可作备用）', variable=engine, value='api').pack(anchor='w')
        base_url, model, key = tk.StringVar(value=cfg['base_url']), tk.StringVar(value=cfg['model']), tk.StringVar()
        days = tk.StringVar(value=str(cfg['days']))
        enabled, auto = tk.BooleanVar(value=cfg['enabled']), tk.BooleanVar(value=cfg['auto_accept'])
        rows = [('接口地址', base_url, '', '默认 OpenRouter，也可填其他 OpenAI 兼容接口地址'),
                ('模型名称', model, '', '例如 openai/gpt-6.1-sol、deepseek/deepseek-v4.1-flash'),
                ('API 密钥', key, '•', '本机已保存密钥，留空表示不修改' if has_key else '尚未保存密钥（仅本机存储）')]
        for number, (label, variable, mask, hint) in enumerate(rows):
            ttk.Label(body, text=label, style='Section.TLabel').grid(row=1 + number * 2, column=0, sticky='w', padx=(0, 14))
            ttk.Entry(body, textvariable=variable, show=mask, width=52).grid(row=1 + number * 2, column=1, sticky='we')
            ttk.Label(body, text=hint, style='Subtitle.TLabel').grid(row=2 + number * 2, column=1, sticky='w', pady=(2, 10))
        ttk.Label(body, text='提炼范围', style='Section.TLabel').grid(row=7, column=0, sticky='w')
        span = ttk.Frame(body)
        span.grid(row=7, column=1, sticky='w')
        ttk.Label(span, text='最近').pack(side='left')
        ttk.Entry(span, textvariable=days, width=6).pack(side='left', padx=6)
        ttk.Label(span, text='天内有更新的对话').pack(side='left')
        ttk.Checkbutton(body, text='启用自动提炼', variable=enabled).grid(
            row=8, column=1, sticky='w', pady=(12, 0))
        ttk.Checkbutton(body, text='建议自动写入，不逐条确认（写入前自动备份）', variable=auto).grid(
            row=9, column=1, sticky='w', pady=(4, 0))
        result = tk.StringVar()
        ttk.Label(body, textvariable=result, wraplength=580, justify='left',
                  foreground=THEME['states']['warn']['fg']).grid(
            row=10, column=0, columnspan=2, sticky='w', pady=(10, 0))
        buttons = ttk.Frame(body)
        buttons.grid(row=11, column=0, columnspan=2, sticky='we', pady=(14, 0))
        answers = queue.Queue()

        def current():
            try:
                span_days = int(days.get())
            except ValueError:
                span_days = cfg['days']
            return {'enabled': bool(enabled.get()), 'engine': engine.get(), 'base_url': base_url.get().strip(),
                    'model': model.get().strip(), 'days': span_days, 'auto_accept': bool(auto.get())}

        def check():
            draft = distill.settings({'distill': current()})
            secret = key.get().strip() or distill.load_key(self.local)
            result.set('正在测试连接…')

            def work():
                try:
                    answers.put('连接正常，模型回复：' + distill.test(draft, secret))
                except distill.DistillError as error:
                    answers.put('连接失败：' + str(error))
                except Exception as error:
                    answers.put(f'连接失败：{type(error).__name__}：{error}')

            threading.Thread(target=work, daemon=True).start()
            poll()

        def poll():
            try:
                result.set(answers.get_nowait())
            except queue.Empty:
                if popup.winfo_exists():
                    popup.after(200, poll)

        def store():
            draft = current()
            secret = key.get().strip()
            if draft['enabled'] and draft['engine'] == 'codex':
                try:
                    distill.codex_command(distill.settings({'distill': draft}))
                except distill.DistillError as error:
                    result.set(str(error))
                    return
            elif draft['enabled'] and not (draft['base_url'] and draft['model'] and (secret or has_key)):
                result.set('启用自动提炼前，请填写接口地址、模型名和密钥。')
                return
            if draft['base_url']:
                try:
                    distill.endpoint(draft['base_url'])
                except distill.DistillError as error:
                    result.set(str(error))
                    return
            self.config['distill'] = distill.settings({'distill': dict(cfg, **draft)})
            self.save_config()
            if secret:
                distill.save_key(self.local, secret)
            saved = distill.load(distill.folder(self.local) / 'status.json', {})
            if saved.get('next_try') or saved.get('last_error'):
                saved.update({'next_try': '', 'last_error': ''})
                distill.save(distill.folder(self.local) / 'status.json', saved)
            popup.destroy()
            self.refresh_context()
            self.request_sync()

        ttk.Button(buttons, text='测试连接', command=check, cursor='hand2').pack(side='left')
        ttk.Button(buttons, text='取消', command=popup.destroy, cursor='hand2').pack(side='right')
        ttk.Button(buttons, text='保存设置', style='Primary.TButton', command=store,
                   cursor='hand2').pack(side='right', padx=8)
        return popup

    def show_details(self):
        report = self.last_report or {}
        lines = [f'AI 记忆同步 · 版本 {plat.VERSION}', '', '各台已连接电脑']
        for device in report.get('device_list', []):
            seen = str(device.get('seen', ''))[:16].replace('T', ' ')
            lines.append(f'• {device.get("name")}{"（本机）" if device.get("self") else ""} · 版本 {device.get("version")}'
                         f' · {device.get("conversations")} 个会话 · 最后活跃 {seen}')
        if not report.get('device_list'):
            lines.append('尚无记录。')
        lines += ['', '官方导出包']
        states = {'imported': '已导入', 'error': '读取失败', 'empty': '没有可读取的聊天', 'not_export': '不是导出包'}
        for source in report.get('exports', {}).get('sources', []):
            counts = '，'.join(f'{app.replace(" export", "")} {n} 个' for app, n in source.get('counts', {}).items())
            lines.append(f'• {states.get(source.get("state"), source.get("state"))} · {source.get("path")}'
                         + (f' · {counts}' if counts else '') + ('（原文件已移走，记录保留）' if source.get('missing') else ''))
        if not report.get('exports', {}).get('sources'):
            lines.append('尚未发现 ChatGPT 或 Claude 的官方导出包。')
        state = report.get('distill', {})
        lines += ['', '共用背景与项目状态',
                  '项目状态文件：' + ('、'.join(report.get('projects', [])) or '还没有。'),
                  f'待确认更新 {state.get("pending", 0)} 条，尚未提炼对话 {state.get("backlog", 0)} 个。',
                  '自动提炼：' + ('已启用' if state.get('enabled') and state.get('configured') else '未启用')
                  + (f'，上次完成 {state["last_run"][:16].replace("T", " ")}' if state.get('last_run') else '')]
        lines += ['', '已写入的全局记忆入口', *(report.get('reader_entries', []) or ['尚未写入。']), '', '待办与提示']
        lines += report.get('warnings', []) or ['无。']
        lines += ['', '本轮运行异常']
        lines += [self.last_error] if self.last_error else (report.get('errors', []) or ['无运行异常。'])
        lines += ['', '跨软件与跨平台同步范围',
                  '• Google Antigravity：自动采集 ~/.gemini/antigravity/brain 会话（Mac / Windows 通用），并写入 ~/.gemini/GEMINI.md 全局规则。',
                  '• Codex / WorkBuddy / Devin Local：采集本机会话并通过全局规则文件读取共用背景与项目状态。',
                  '• 云端 Devin：可使用“云端 Devin 摘要”，或在对话中连接本机读取档案。',
                  '• ChatGPT / Claude 云端对话：通过官方导出 ZIP 自动合并；Grok Bot 云端记忆与 Muse 待接入。',
                  '', '运行日志路径', str(self.local / 'sync.log')]
        self.text_popup('同步详细状态', '\n'.join(lines), '820x580')

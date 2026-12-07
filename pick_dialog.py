"""Native file chooser run as a short-lived process, because a browser page cannot report real paths."""
import sys
import tkinter as tk
from tkinter import filedialog


def main():
    kind, target = sys.argv[1], sys.argv[2]
    root = tk.Tk()
    root.withdraw()
    root.attributes('-topmost', True)
    root.update()
    if kind == 'folder':
        picked = filedialog.askdirectory(title='选择已解压的导出文件夹', parent=root)
    else:
        picked = filedialog.askopenfilename(
            title='选择官方导出的 ZIP 文件', parent=root,
            filetypes=[('导出包', ('.zip', '.json')), ('所有文件', '*')])
    with open(target, 'w', encoding='utf-8') as handle:
        handle.write(picked or '')
    root.destroy()


if __name__ == '__main__':
    main()

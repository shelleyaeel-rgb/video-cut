"""PyInstaller entry point for the desktop editor."""
import multiprocessing


if __name__ == '__main__':
    multiprocessing.freeze_support()
    from videocut.desktop import main
    raise SystemExit(main())

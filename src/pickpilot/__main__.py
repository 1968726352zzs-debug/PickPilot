"""让 python -m pickpilot 和安装后的 pickpilot 命令共用参数、行为与退出码。"""

from pickpilot.main import main

if __name__ == "__main__":
    raise SystemExit(main())

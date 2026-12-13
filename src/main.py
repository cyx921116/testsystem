"""入口脚本：等价于 ``python -m testsystem``，供 PyCharm 等 IDE 直接运行/调试。"""
from testsystem import main


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass

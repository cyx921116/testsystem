"""PyInstaller 打包入口（见同目录的 testsystem.spec 与 build.py）。

只做一件事：调用包里的 main()。main() 的第一步就是 multiprocessing.freeze_support()——
打包版的老化通道子进程会带着 --multiprocessing-fork 参数重新启动本程序，必须先交给它处理。
"""

from testsystem import main

if __name__ == "__main__":
    main()

"""Command line of the payment service.

  python3 -m hrpay                    run the service
  python3 -m hrpay set-password PW    set the admin password (used by the StartOS Set Password action)
"""
import os
import sys
import threading

from .core import NodeRpc, Shop, save_password
from .web import make_servers, watcher


def main(argv: list[str]) -> int:
    data_dir = os.environ.get("HRPAY_DATA_DIR", "/data")
    if argv[:1] == ["set-password"]:
        if len(argv) != 2 or len(argv[1]) < 12:
            print("usage: set-password PASSWORD (12 characters or more)", file=sys.stderr)
            return 2
        save_password(data_dir, argv[1])
        print("password set")
        return 0
    if argv:
        print(__doc__, file=sys.stderr)
        return 2

    rpc = NodeRpc(os.environ.get("HRPAY_RPC_URL", "http://127.0.0.1:8332"),
                  cookie_file=os.environ.get("HRPAY_RPC_COOKIE_FILE", ""),
                  userpass=os.environ.get("HRPAY_RPC_USERPASS", ""))
    shop = Shop(data_dir, rpc)
    host = os.environ.get("HRPAY_HOST", "0.0.0.0")
    public, admin = make_servers(shop, host, int(os.environ.get("HRPAY_PUBLIC_PORT", "8080")),
                                 int(os.environ.get("HRPAY_ADMIN_PORT", "8081")), data_dir)
    stop = threading.Event()
    threading.Thread(target=watcher, args=(shop, stop), daemon=True).start()
    threading.Thread(target=admin.serve_forever, daemon=True).start()
    print("payment service running", flush=True)
    try:
        public.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        public.shutdown()
        admin.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

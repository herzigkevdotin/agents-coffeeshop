"""Leitet das Seccomp-Profil des Medien-Workers aus dem Docker-Standardprofil ab.

Aufruf: python scripts/make_seccomp.py default.json > deploy/seccomp/media-worker.json
Quelle: https://github.com/moby/profiles/blob/main/seccomp/default.json

Gegenüber dem Standard entfallen alle Netzwerk-Aufrufe und alles, was Python und
ffmpeg nicht brauchen, vor allem Schnittstellen mit vielen Kernel-Lücken.
"""

import json
import sys

REMOVE = set(
    # Netzwerk: Der Worker bekommt nicht einmal einen Socket.
    "socket socketpair socketcall bind connect listen accept accept4 getsockname getpeername getsockopt "
    "setsockopt shutdown send sendto sendmsg sendmmsg recv recvfrom recvmsg recvmmsg recvmmsg_time64 "
    # Kernel-Angriffsfläche ohne Nutzen für den Worker
    "ptrace process_vm_readv process_vm_writev process_mrelease memfd_secret name_to_handle_at "
    "io_setup io_submit io_cancel io_destroy io_getevents io_pgetevents io_pgetevents_time64 "
    "mknod mknodat fanotify_mark inotify_init inotify_init1 inotify_add_watch inotify_rm_watch "
    "personality modify_ldt remap_file_pages vmsplice splice tee uretprobe "
    "mq_open mq_unlink mq_notify mq_getsetattr mq_timedsend mq_timedsend_time64 mq_timedreceive "
    "mq_timedreceive_time64 msgctl msgget msgrcv msgsnd semctl semget semop semtimedop semtimedop_time64 "
    "shmat shmctl shmdt shmget ipc adjtimex clock_adjtime clock_adjtime64 "
    "setxattr lsetxattr fsetxattr setxattrat removexattr lremovexattr fremovexattr removexattrat "
    "listmount statmount syncfs sync chown chown32 fchown fchown32 fchownat lchown lchown32".split()
)


def main() -> None:
    profile = json.load(open(sys.argv[1]))
    rules = []
    for rule in profile["syscalls"]:
        if (rule.get("includes") or {}).get("caps"):
            continue  # Der Worker hat keine Capabilities.
        names = [n for n in rule["names"] if n not in REMOVE]
        if names:
            rules.append({**rule, "names": names})
    profile["syscalls"] = rules
    json.dump(profile, sys.stdout, indent=1)
    print()


if __name__ == "__main__":
    main()

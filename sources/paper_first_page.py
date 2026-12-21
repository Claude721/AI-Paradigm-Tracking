"""Isolated worker for the paper identity gate. Pipe only, no file output."""
import io
import sys


def main():
    if sys.platform.startswith("linux"):
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (384 * 1024**2, 384 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CPU, (4, 5))
    from pypdf import PdfReader
    limit = int(sys.argv[1])
    reader = PdfReader(io.BytesIO(sys.stdin.buffer.read(limit)))
    sys.stdout.buffer.write(reader.pages[0].extract_text()[:16000].encode("utf-8"))


if __name__ == "__main__":
    main()

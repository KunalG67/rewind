from packaging.pylock import Pylock, PylockValidationError


def main() -> None:
    """Read a lockfile entry with a mixed-separator path."""
    artifact = {
        "path": "dist/files\\example-1.0.tar.gz",
        "hashes": {"sha256": "f" * 64},
    }
    data = {
        "lock-version": "1.0",
        "created-by": "pip",
        "packages": [{"name": "example", "version": "1.0", "sdist": artifact}],
    }
    try:
        lock = Pylock.from_dict(data)
    except PylockValidationError as error:
        print(error)
    else:
        sdist = lock.packages[0].sdist
        assert sdist is not None
        print(sdist.filename)


if __name__ == "__main__":
    main()

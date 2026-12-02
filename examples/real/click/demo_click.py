import click


def main() -> None:
    """Print the command summary from a group help page."""
    command = click.Command("weigh", help="Weigh apples vs. pears.")
    group = click.Group("fruit", commands={"weigh": command})
    with click.Context(group, info_name="fruit", terminal_width=80) as context:
        print(group.get_help(context))


if __name__ == "__main__":
    main()

"""Public project selection for small static websites and one-file handoffs."""

from itertools import islice
import re


NAME = re.compile(r'[A-Za-z0-9_.-]{1,100}')


class PortfolioChoiceError(ValueError):
    """An explicit selection cannot be served as a complete public portfolio."""


def parse_selection(values):
    ordered = []
    for value in values:
        for raw in value.split(','):
            name = raw.strip().lower()
            if not NAME.fullmatch(name) or name in ('.', '..'):
                raise ValueError('Use repository names without an owner or URL.')
            if name not in ordered:
                ordered.append(name)
            if len(ordered) > 12:
                raise ValueError('Choose up to 12 distinct repositories.')
    return ordered


def _publishable(row, owner):
    name = row['name']
    return (row['is_private'] is False and not row.get('is_fork') and not row.get('archived')
            and isinstance(name, str) and NAME.fullmatch(name) and name not in ('.', '..')
            and name.casefold() != owner.casefold()
            and row['full_name'].casefold() == f'{owner}/{name}'.casefold()
            and isinstance(row['description'], str) and row['description'].strip())


def select_projects(snapshot, owner, selection, limit):
    if selection:
        rows = [snapshot.find_project(name) for name in selection]
        if any(row is None or not _publishable(row, owner) for row in rows):
            raise PortfolioChoiceError('Choose public, active projects with descriptions.')
    else:
        ranked = snapshot.ordered('portfolio', lambda row: (
            row['stars'], row.get('pushed_at') or '', row['id'],
        ))
        rows = (row for row in ranked if _publishable(row, owner))

    return [
        dict(name=row['name'], url=f"https://github.com/{row['full_name']}",
             description=row['description'].strip(), language=row['language'], stars=row['stars'])
        for row in islice(rows, limit)
    ]

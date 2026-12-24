"""Reading materials science and chemistry out of a dataset's own words.

Standard library only, no network: :func:`extract` turns text into facts, each
with the words it rests on. See :mod:`mdf.core.context` for the part that
collects the text.
"""

from mdf.science.extract import Fact, Source, extract, search_aliases

__all__ = ["Fact", "Source", "extract", "search_aliases"]

"""Warm-up, part 1 of your submission: properties of a topological sort.

TODO(students): implement is_valid_toposort().

Grading calls it directly, with outputs of incorrect implementations and of
several correct ones. It must return True for every correct order and False
for every incorrect one, for any DAG as described in pbt/toposort.py.
Do not change the imports.
"""

from __future__ import annotations

from collections.abc import Sequence

def is_valid_toposort(
    nodes: Sequence[int], edges: Sequence[tuple[int, int]], order: Sequence[int]
) -> bool:

    """True if `order` is a topological order of the DAG (nodes, edges)."""

    seenNodes = []
    for node in order:
        if len(seenNodes) == 0:
            seenNodes.append(node)
        elif node not in nodes:
            return False
        elif node in seenNodes:
            return False
        else:
            for edge in edges:
                if edge[1] == node and edge[0] in nodes:
                    if edge[0] not in seenNodes:
                        return False
            seenNodes.append(node)
    return True
        

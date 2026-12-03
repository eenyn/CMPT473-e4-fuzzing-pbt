"""Main task, part 2 of your submission: properties of a resolution.

TODO(students): implement is_valid_solution().

It must return True exactly when `solution` is valid for `problem` according
to the specification in pbt/resolver.py. Grading calls it with outputs of
incorrect resolvers and of several correct ones, including correct resolvers
that choose different solutions than the provided one.

Hint: the specification has four conditions. A function that checks three
of them will accept some incorrect resolvers.
"""

from __future__ import annotations

from pbt.resolver import Problem, Solution


def is_valid_solution(problem: Problem, solution: Solution) -> bool:
    """True if `solution` is a valid solution for `problem`."""

    #   1. every chosen (package, version) is a release in the index;

    for key in solution:
        keyFlag = False
        for rel in problem.releases:
            if key == rel.package and solution[key] == rel.version:
                keyFlag = True
        if keyFlag == False:
            return False
                
    #   2. every root requirement is satisfied: its package is chosen, at a
    #      version inside the requirement's range;

    for req in problem.root:
        if req.package not in solution:
            return False
        elif solution[req.package] < req.low or solution[req.package] > req.high:
            return False

    #   3. every requirement of every chosen release is satisfied in the same way;

    for key in solution:
        for rel in problem.releases:
            if rel.package == key and rel.version == solution[key] and rel.requires != ():
                for req in rel.requires:
                    if req.package not in solution:
                        return False
                    elif solution[req.package] < req.low or solution[req.package] > req.high:
                        return False

    #   4. every chosen package is needed: it is reachable from the root
    #      requirements by following the requirements of chosen releases.

    for key in solution:
        print(key)
        needFlag = False
        for req in problem.root:
            if req.package == key and solution[key] >= req.low and solution[key] <= req.high:
                needFlag = True
        for rel in problem.releases:
            if rel.package in solution and rel.version == solution[rel.package] and rel.requires != ():
                for relReq in rel.requires:
                    if relReq.package == key and solution[key] >= relReq.low and solution[key] <= relReq.high:
                        needFlag = True
        if needFlag == False:
            return False

    return True
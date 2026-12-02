"""Phase 2 adaptation: your improved generator.

TODO(students): implement generate().

Before changing anything, write down your hypothesis: which pipeline stage
or code your change should reach, and why the naive generator cannot. Then
make one targeted change and measure its effect with run-trials and covtrace.

You may reuse code from naive.py.
"""

from __future__ import annotations

import random

from sheetgen.grammar import (  # noqa: F401 (for your implementation)
    GRAMMAR,
    START,
    cheapest_expansions,
    is_nonterminal,
)

def generate(rng: random.Random, *, max_depth: int = 20) -> str:
    """Returns one sheet derived at random from GRAMMAR.

    All randomness must come from `rng`, so that a seed reproduces a corpus.
    """
    input = []                  # working list of terminal symbols
    symList = [(START, 0)]      # stack of tuples containing (nonterminal: Symbol, depth: int)
    debug = True

    # continue looping until all symbols processed
    while symList:
        (symbol, depth) = symList.pop()     # check leftmost symbol
        if debug: print("popping from symList: ("+symbol+","+str(depth)+")")

        # symbol is nonterminal, process
        if is_nonterminal(symbol):
            if debug: print("symbol nonterminal: "+symbol)
            rerolls = 0
            maxEmptyReroll = 2
            maxLineReroll = 3

            if depth >= max_depth:
                if debug: print("max depth reached: "+str(depth)+" >= "+str(max_depth))
                # choose randomly from cheapest expansions
                gramTuple = rng.choice(cheapest_expansions(symbol))

                # if <lines> --> (), reroll
                while symbol == "<lines>" \
                and not gramTuple \
                and rerolls < maxEmptyReroll:
                    if debug: print("<lines> --> empty, reroll "+str(rerolls+1))
                    gramTuple = rng.choice(cheapest_expansions(symbol))
                    rerolls += 1

                # rerolls = 0     # reset for next probability manipulation

                # if <line> --> comment or newline, reroll
                while symbol == "<line>" \
                and ("# a comment\n" in gramTuple or "\n" in gramTuple) \
                and ("<cell>" not in gramTuple) \
                and rerolls < maxLineReroll:
                    if debug: print("<line> --> comment/newline, reroll "+str(rerolls+1))
                    gramTuple = rng.choice(cheapest_expansions(symbol))
                    rerolls += 1
            else:
                if debug: print("depth ok: "+str(depth)+" < "+str(max_depth))
                # choose randomly from all expansions
                gramTuple = rng.choice(GRAMMAR[symbol])

                # if <lines> --> (), reroll
                while symbol == "<lines>" \
                and not gramTuple \
                and rerolls < maxEmptyReroll:
                    if debug: print("<lines> --> empty, reroll "+str(rerolls+1))
                    gramTuple = rng.choice(GRAMMAR[symbol])
                    rerolls += 1

                # rerolls = 0     # reset for next probability manipulation

                # if <line> --> comment or newline, reroll
                while symbol == "<line>" \
                and ("# a comment\n" in gramTuple or "\n" in gramTuple) \
                and ("<cell>" not in gramTuple) \
                and rerolls < maxLineReroll:
                    if debug: print("<line> --> comment/newline, reroll "+str(rerolls+1))
                    gramTuple = rng.choice(GRAMMAR[symbol])
                    rerolls += 1

            # push backwards onto stack (leftmost symbol focus)
            if debug: print("gramTuple chosen: ("+','.join(gramTuple)+")")
            for newSym in reversed(gramTuple):
                if debug: print("appending new tuple to symList: ("+newSym+","+str(depth+1)+")")
                symList.append((newSym, depth+1))

        # symbol is terminal, add to generated input
        else:
            if debug: print("symbol terminal, adding to input: "+symbol)
            input.append(symbol)
            if debug: print("current input: "+''.join(input))

    # recombine strings into generated sheet string
    if debug: print("FINISHED SHEET GENERATION: \n"+''.join(input))
    return ''.join(input)

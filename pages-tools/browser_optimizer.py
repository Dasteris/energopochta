"""Exact small-portfolio solver for the browser's common paths."""
from collections import defaultdict

from decision_engine import greedy_pick


class PortfolioTooLarge(RuntimeError):
    """The full HiGHS solver should handle a larger frontier."""


def optimize(candidates, budget):
    eligible = [item for item in candidates if item['value'] > 0 and item['investment'] <= budget]
    greedy = greedy_pick(eligible, budget, lambda item: (
        item['investment'] != 0, -item['value'] / max(1, item['investment']), item['key'],
    ))
    grouped = defaultdict(list)
    for item in eligible:
        grouped[item['group']].append(item)
    best_unconstrained = [max(group, key=lambda item: (item['value'], -item['investment'])) for group in grouped.values()]
    if sum(item['investment'] for item in best_unconstrained) <= budget:
        return best_unconstrained, greedy, 'optimal'

    # Cost -> (objective, selected measures). Discard states that cost more
    # without improving value. Every extension uses the previous group frontier.
    frontier = {0: (0, ())}
    expansions = 0
    for group in grouped.values():
        expansions += len(frontier) * len(group)
        if expansions > 300_000:
            raise PortfolioTooLarge
        combined = frontier.copy()
        for item in group:
            for cost, (value, selected) in frontier.items():
                new_cost = cost + item['investment']
                new_value = value + item['value']
                if new_cost <= budget and new_value > combined.get(new_cost, (-1, ()))[0]:
                    combined[new_cost] = (new_value, selected + (item,))
        frontier = {}
        best_value = -1
        for cost, state in sorted(combined.items()):
            if state[0] > best_value:
                frontier[cost] = state
                best_value = state[0]
    return list(next(reversed(frontier.values()))[1]), greedy, 'optimal'

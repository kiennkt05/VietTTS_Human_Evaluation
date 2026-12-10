"""Create shared listening blocks and blind per-evaluator orders."""

import itertools
import math
import random
from bisect import bisect_left
from collections import Counter, defaultdict


def make_sessions(samples, count, seed):
    """Spread each category to within one item across sessions, balancing seconds."""
    if not samples:
        return []
    count = min(count, len(samples))
    rng = random.Random(seed)
    groups = defaultdict(list)
    shuffled = list(samples)
    rng.shuffle(shuffled)
    for sample in shuffled:
        groups[sample['category_key']].append(sample)

    sessions = [[] for _ in range(count)]
    totals = [0.0] * count
    scripts = [Counter() for _ in range(count)]
    # Long categories go first. Deal their longest items into the lightest
    # sessions, with at most one item per session in each round.
    categories = sorted(groups.values(), key=lambda group: -sum(x['duration_seconds'] for x in group))
    for group in categories:
        group.sort(key=lambda sample: -sample['duration_seconds'])
        for start in range(0, len(group), count):
            candidates = list(range(count))
            rng.shuffle(candidates)
            for sample in group[start:start + count]:
                script = sample['script_key']
                index = min(candidates, key=lambda i: (totals[i], scripts[i][script]))
                candidates.remove(index)
                sessions[index].append(sample)
                totals[index] += sample['duration_seconds']
                scripts[index][script] += 1

    # A same-category swap preserves the exact category quotas. A few passes
    # over the lightest and heaviest sessions improve the greedy allocation.
    for _ in range(count):
        low = min(range(count), key=totals.__getitem__)
        high = max(range(count), key=totals.__getitem__)
        gap = totals[high] - totals[low]
        if gap <= 0:
            break
        low_by_category = defaultdict(list)
        for j, sample in enumerate(sessions[low]):
            low_by_category[sample['category_key']].append((sample['duration_seconds'], j))
        for choices in low_by_category.values():
            choices.sort()
        best = (gap, 0, 0, 0.0)
        for i, heavy in enumerate(sessions[high]):
            choices = low_by_category[heavy['category_key']]
            seconds = heavy['duration_seconds']
            center = bisect_left(choices, (seconds-gap/2, 0))
            for light_seconds, j in choices[max(0,center-1):center+1]:
                difference = seconds - light_seconds
                new_gap = abs(gap - 2 * difference)
                if new_gap < best[0] - 1e-9:
                    best = (new_gap, i, j, difference)
        if not best[3]:
            break
        _, i, j, difference = best
        sessions[high][i], sessions[low][j] = sessions[low][j], sessions[high][i]
        totals[high] -= difference
        totals[low] += difference

    rng.shuffle(sessions)
    return sessions


def evaluator_order(rows, seed, existing):
    """Shuffle a session, avoiding known identical orders where possible."""
    rng = random.Random(seed)
    rows = list(rows)
    rng.shuffle(rows)
    # Prefer interleaving categories and avoiding adjacent identical scripts.
    by_category = defaultdict(list)
    for row in rows:
        by_category[row['category_key']].append(row)
    order = []
    while by_category:
        previous = order[-1] if order else None
        category = min(by_category, key=lambda key: (
            previous is not None and previous['category_key'] == key,
            -len(by_category[key]), rng.random()))
        pool = by_category[category]
        index = next((i for i, row in enumerate(pool)
                      if previous is None or row['script_key'] != previous['script_key']), 0)
        order.append(pool.pop(index))
        if not pool:
            del by_category[category]
    preferred = tuple(row['sample_id'] for row in order)
    if preferred not in existing:
        return preferred
    for _ in range(min(2 * len(existing), 50)):
        rng.shuffle(rows)
        candidate = tuple(row['sample_id'] for row in rows)
        if candidate not in existing:
            return candidate
    # If every possible order is already in use, the preferred order can repeat.
    if len(rows) < 20 and math.factorial(len(rows)) <= len(existing):
        return preferred
    return next(candidate for candidate in itertools.permutations(preferred) if candidate not in existing)

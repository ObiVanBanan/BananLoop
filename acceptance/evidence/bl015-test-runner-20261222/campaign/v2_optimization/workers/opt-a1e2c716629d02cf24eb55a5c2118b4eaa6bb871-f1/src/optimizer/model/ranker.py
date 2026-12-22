THRESHOLD = 1

def ranker(case):
    return int(case['value'] >= THRESHOLD)

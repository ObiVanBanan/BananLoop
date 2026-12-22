THRESHOLD = 2

def ranker(case):
    return int(case['value'] >= THRESHOLD)

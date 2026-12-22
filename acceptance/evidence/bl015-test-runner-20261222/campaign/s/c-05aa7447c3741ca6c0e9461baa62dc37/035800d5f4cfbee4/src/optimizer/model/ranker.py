THRESHOLD = 99

def ranker(case):
    return int(case['value'] >= THRESHOLD)

THRESHOLD = 98

def ranker(case):
    return int(case['value'] >= THRESHOLD)

def judge_cpu(samples, limit):
    return "fail" if samples[0] > limit else "pass"


def judge_memory(samples, limit):
    return "fail" if samples[0] > limit else "pass"

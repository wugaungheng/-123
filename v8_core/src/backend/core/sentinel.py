"""sentinel: self_code 生成的模块说明（V8 self_code 直改演示，非核心链路）。"""
import math
import time
import os
import threading
from collections import deque

__all__ = ["CognitiveSentinel"]

class CognitiveSentinel:
    def __init__(self, log_file='system_cognitive.log', alert_file='sentinel_alerts.txt'):
        self.log_file = log_file
        self.alert_file = alert_file
        self.entropy_history = deque(maxlen=50)
        self.threshold_factor = 2.5  # 漂移阈值倍数
        self._thread = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._file_pos = 0
        self._latest = None
        self._alert_count = 0
        self._on_alert = None

    def stop(self):
        """停止后台监控线程。"""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _monitor_loop(self, interval):
        if not os.path.exists(self.log_file):
            try:
                with open(self.log_file, 'w') as f:
                    f.write("Sentinel Initialized.\n")
            except OSError:
                pass
        while not self._stop_event.is_set():
            try:
                lines = []
                with open(self.log_file, 'r', encoding='utf-8', errors='replace') as f:
                    f.seek(self._file_pos)
                    new_data = f.read()
                    self._file_pos = f.tell()
                if new_data:
                    lines = new_data.splitlines()
                for line in lines:
                    if not line.strip():
                        continue
                    current_entropy = self.calculate_shannon_entropy(line)
                    baseline = self.get_baseline()
                    drifted = len(self.entropy_history) > 5 and current_entropy > baseline * self.threshold_factor
                    info = {
                        "entropy": current_entropy,
                        "baseline": baseline,
                        "drifted": drifted,
                        "line": line.strip(),
                        "time": time.time()
                    }
                    if drifted:
                        self._alert_count += 1
                        alert_msg = f"[ALERT] Cognitive Drift Detected! Value: {current_entropy:.4f} | Baseline: {baseline:.4f} | Line: {line.strip()}\n"
                        try:
                            with open(self.alert_file, 'a', encoding='utf-8') as af:
                                af.write(f"{time.ctime()} - {alert_msg}")
                        except OSError:
                            pass
                        if self._on_alert:
                            try:
                                self._on_alert(info)
                            except Exception:
                                pass
                    self.entropy_history.append(current_entropy)
                    with self._lock:
                        self._latest = info
            except Exception:
                pass
            self._stop_event.wait(interval)

    def get_latest(self):
        """返回最新一次日志行语义熵分析结果 dict；尚未采样返回 None。"""
        with self._lock:
            return self._latest

    def get_stats(self):
        """返回哨兵运行统计：累计预警数、熵历史长度、最新值。"""
        with self._lock:
            return {
                "alert_count": self._alert_count,
                "history_len": len(self.entropy_history),
                "latest": self._latest
            }

    def calculate_shannon_entropy(self, text):
        if not text:
            return 0
        freq = {}
        for char in text:
            freq[char] = freq.get(char, 0) + 1
        
        entropy = 0
        for count in freq.values():
            p_x = count / len(text)
            entropy -= p_x * math.log2(p_x)
        return entropy

    def get_baseline(self):
        if not self.entropy_history:
            return 0
        return sum(self.entropy_history) / len(self.entropy_history)

    def monitor(self, iterations=20, start_from_beginning=False):
        print(f"--- Cognitive Sentinel Active: Monitoring {self.log_file} ---")
        if not os.path.exists(self.log_file):
            with open(self.log_file, 'w') as f: f.write("Sentinel Initialized.\n")

        try:
            with open(self.log_file, 'r') as f:
                if not start_from_beginning:
                    f.seek(0, os.SEEK_END)
                count = 0
                start_time = time.time()
                while count < iterations and (time.time() - start_time < 10):
                    line = f.readline()
                    if not line:
                        time.sleep(0.1)
                        continue
                    current_entropy = self.calculate_shannon_entropy(line)
                    baseline = self.get_baseline()
                    if len(self.entropy_history) > 5 and current_entropy > baseline * self.threshold_factor:
                        alert_msg = f"[ALERT] Cognitive Drift Detected! Value: {current_entropy:.4f} | Baseline: {baseline:.4f} | Line: {line.strip()}\n"
                        print(alert_msg.strip())
                        with open(self.alert_file, 'a') as af:
                            af.write(f"{time.ctime()} - {alert_msg}")
                    else:
                        print(f"Scanning... Entropy: {current_entropy:.4f} | Status: STABLE")
                    self.entropy_history.append(current_entropy)
                    count += 1
        except KeyboardInterrupt:
            print("Sentinel stopped by user.")

if __name__ == '__main__':
    import sys
    is_test = '--test' in sys.argv
    sentinel = CognitiveSentinel()
    sentinel.monitor(iterations=20, start_from_beginning=is_test)
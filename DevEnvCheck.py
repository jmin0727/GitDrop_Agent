import os
import platform
import subprocess
import sys

# -------------
def check_system_env():
    print("=" * 50)
    print("1. OS 및 Python 환경 정보")
    print("=" * 50)
    print(f"OS 정보: {platform.system()} {platform.release()} ({platform.version()})")
    print(f"아키텍처: {platform.machine()}")
    print(f"Python 버전: {sys.version.split()[0]}")
    print(f"실행 경로(CWD): {os.getcwd()}")

    print("\n" + "=" * 50)
    print("2. 주요 환경 변수 (Environment Variables)")
    print("=" * 50)
    
    # 확인하고 싶은 환경변수 키 지정 (없으면 '설정되지 않음' 출력)
    target_envs = ["PATH", "VIRTUAL_ENV", "CONDA_DEFAULT_ENV", "CUDA_VISIBLE_DEVICES"]
    for key in target_envs:
        val = os.environ.get(key, "설정되지 않음")
        # PATH는 너무 길어서 앞부분만 출력
        if key == "PATH" and len(val) > 60:
            val = val[:60] + "..."
        print(f"{key}: {val}")

    print("\n" + "=" * 50)
    print("3. CPU 정보")
    print("=" * 50)
    print(f"논리 코어 수 (os): {os.cpu_count()}")
    
    # psutil이 설치되어 있다면 상세 정보(사용률, 메모리 등) 출력
    try:
        import psutil
        print(f"물리 코어 수: {psutil.cpu_count(logical=False)}")
        print(f"현재 CPU 사용률: {psutil.cpu_percent(interval=0.5)}%")
        mem = psutil.virtual_memory()
        print(f"메모리 사용량: {mem.used / (1024**3):.2f}GB / {mem.total / (1024**3):.2f}GB ({mem.percent}%)")
    except ImportError:
        print("상세 CPU/메모리 사용률을 보려면 'pip install psutil'을 실행하세요.")

    print("\n" + "=" * 50)
    print("4. GPU 정보 (NVIDIA / PyTorch 기준)")
    print("=" * 50)
    # -------------
    # 방법 A: PyTorch가 설치된 경우 (딥러닝 환경에 가장 추천)
    try:
        import torch
        if torch.cuda.is_available():
            gpu_count = torch.cuda.device_count()
            print(f"[PyTorch] CUDA 사용 가능 (GPU 개수: {gpu_count}개)")
            for i in range(gpu_count):
                print(f"  - GPU {i}: {torch.cuda.get_device_name(i)}")
        elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            print("[PyTorch] Apple Silicon GPU (MPS) 사용 가능")
        else:
            print("[PyTorch] 사용 가능한 GPU가 없습니다. (CPU 모드)")
    except ImportError:
        # 방법 B: PyTorch가 없을 때 nvidia-smi 명령어로 직접 체크
        try:
            nvidia_smi = subprocess.check_output(
                ["nvidia-smi", "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader"],
                encoding="utf-8"
            )
            print("[nvidia-smi] 감지된 NVIDIA GPU:")
            for line in nvidia_smi.strip().split("\n"):
                print(f"  - {line}")
        except (FileNotFoundError, subprocess.CalledProcessError):
            print("NVIDIA GPU 또는 드라이버(nvidia-smi)를 찾을 수 없습니다.")

if __name__ == "__main__":
    check_system_env()
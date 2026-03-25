import os
import sys
import subprocess

def build():
    print("Building standalone executable using PyInstaller...")
    
    # Ensure pyinstaller and requirements are installed
    try:
        import PyInstaller
    except ImportError:
        print("PyInstaller not found. Installing...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "pyinstaller"])
    
    # Install dependencies from requirements.txt
    if os.path.exists("requirements.txt"):
        print("Installing dependencies from requirements.txt...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-r", "requirements.txt"])

    # Get certifi's CA bundle path to include in the binary
    import certifi
    cacert_path = certifi.where()

    # Command: 
    # --onefile: Bundle everything into a single .exe / binary
    # --noconsole: Don't show the command prompt window (background app)
    # --name: Name of the output file
    # --add-data: Bundle certifi CA certs for HTTPS on all platforms
    sep = ";" if sys.platform == "win32" else ":"
    cmd = [
        "pyinstaller",
        "--onefile",
        "--noconsole",
        "--name", "WorkPulseAgent",
        "--add-data", f"{cacert_path}{sep}certifi",
        "main.py"
    ]
    
    print(f"Running: {' '.join(cmd)}")
    subprocess.check_call(cmd)
    
    print("\n" + "="*50)
    print("SUCCESS! Your standalone app is ready.")
    if sys.platform == "win32":
        print("Location: dist/WorkPulseAgent.exe")
    else:
        print("Location: dist/WorkPulseAgent")
    print("="*50)
    print("\nYou can now distribute the file in the 'dist' folder to your employees.")
    print("They do NOT need Python installed to run it.")

if __name__ == "__main__":
    try:
        build()
    except Exception as e:
        print(f"Build failed: {e}")
        print("\nTip: Make sure you have all requirements installed (pip install -r requirements.txt) before building.")

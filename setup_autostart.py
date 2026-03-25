import os
import sys
import platform
import shutil

def setup_windows():
    startup_dir = os.path.join(os.getenv('APPDATA'), 'Microsoft', 'Windows', 'Start Menu', 'Programs', 'Startup')
    script_path = os.path.abspath('main.py')
    python_exe = sys.executable
    
    # Create a simple batch file to run the agent
    bat_path = os.path.join(startup_dir, 'WorkPulseAgent.bat')
    with open(bat_path, 'w') as f:
        f.write(f'@echo off\ncd /d "{os.path.dirname(script_path)}"\nstart "" "{python_exe}" "{script_path}"\n')
    
    print(f"Added to Windows Startup: {bat_path}")

def setup_linux():
    autostart_dir = os.path.expanduser('~/.config/autostart')
    if not os.path.exists(autostart_dir):
        os.makedirs(autostart_dir)
        
    binary_path = os.path.join(os.getcwd(), 'dist', 'WorkPulseAgent')
    if not os.path.exists(binary_path):
        binary_path = os.path.abspath('WorkPulseAgent')
    
    desktop_file = os.path.join(autostart_dir, 'workpulse-agent.desktop')
    with open(desktop_file, 'w') as f:
        f.write(f'''[Desktop Entry]
Type=Application
Name=WorkPulse Desktop Agent
Exec={binary_path}
Hidden=false
NoDisplay=false
X-GNOME-Autostart-enabled=true
Comment=Monitors productivity and activity
''')
    
    os.chmod(desktop_file, 0o755)
    print(f"Added to Linux Autostart: {desktop_file}")

if __name__ == "__main__":
    system = platform.system()
    try:
        if system == "Windows":
            setup_windows()
        elif system == "Linux":
            setup_linux()
        else:
            print(f"Auto-start not supported for {system}")
            sys.exit(1)
            
        print("\nSetup complete! The agent will now start automatically when you log in.")
        print("Make sure you have configured your credentials in config.json or via command line first.")
    except Exception as e:
        print(f"Setup failed: {e}")

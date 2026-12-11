
import platform
import datetime
import shutil

print("================================")
print("   LINUX SYSTEM HEALTH CHECK")
print("================================")

print("Hostname:", platform.node())
print("Operating System:", platform.system())
print("OS Version:", platform.release())
print("Python Version:", platform.python_version())

total, used, free = shutil.disk_usage("/")

print("\nDisk Usage:")
print("Total:", round(total / (1024**3), 2), "GB")
print("Used:", round(used / (1024**3), 2), "GB")
print("Free:", round(free / (1024**3), 2), "GB")

print("\nExecution Time:", datetime.datetime.now())

print("\nSTATUS: System Health Check Completed Successfully!")

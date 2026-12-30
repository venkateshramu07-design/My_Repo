import socket,pytest,sys,os
sys.path.insert(0,os.getcwd())
def deny(*a,**k):raise AssertionError("External network disabled for tests")
socket.socket.connect=socket.socket.connect_ex=socket.getaddrinfo=deny
raise SystemExit(pytest.main(['-p','no:cacheprovider','-q','--tb=short','tests/test_independent.py']))

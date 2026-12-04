# GTUBE should be blocked, see https://rspamd.com/doc/gtube_patterns.html
EMAIL_TEST_INBOUND=1 python3 tests/email_test.py "XJS*C4JDBQADN1.NSBN3*2IDNEN*GTUBE-STANDARD-ANTI-UBE-TEST-EMAIL*C.34X"
if [ $? -ne 25 ]; then
	exit 1
fi

exit 0

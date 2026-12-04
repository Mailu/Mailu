# GTUBE is an inbound spam test, so submit it without SMTP authentication.
python3 tests/email_test.py --unauthenticated "XJS*C4JDBQADN1.NSBN3*2IDNEN*GTUBE-STANDARD-ANTI-UBE-TEST-EMAIL*C.34X"
if [ $? -ne 25 ]; then
	exit 1
fi

exit 0

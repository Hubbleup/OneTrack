import importlib.util
import pathlib
import unittest
from unittest.mock import patch


MODULE_PATH = pathlib.Path(__file__).resolve().parents[1] / 'pages' / '4_Expense_Tracker.py'

spec = importlib.util.spec_from_file_location('expense_tracker', MODULE_PATH)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class BankStatementParsingTests(unittest.TestCase):
    def test_parse_bank_statement_text_supports_slash_dates_and_credit_debit_columns(self):
        statement_text = '''
        Date        Description                Debit          Credit
        01/08/2024  SAMPLE SHOP               32.50
        02/08/2024  SAMPLE INCOME             0.00           1800.00
        03/08/2024  SAMPLE CAFE               45.00
        '''

        df = module.parse_bank_statement_text(statement_text)

        self.assertFalse(df.empty)
        self.assertEqual(len(df), 3)
        self.assertIn('Expense', df['Category'].values)
        self.assertIn('Income', df['Category'].values)
        self.assertGreater(df['Amount'].abs().sum(), 0)

    def test_extract_pdf_text_uses_ocr_when_direct_text_is_empty(self):
        with patch('pdfplumber.open', side_effect=Exception('not readable')):
            with patch.object(module, 'convert_from_bytes', return_value=[object()]):
                with patch.object(module.pytesseract, 'image_to_string', return_value='01/08/2024 SAMPLE SHOP 32.50'):
                    result = module.extract_pdf_text(b'fake-pdf')

        self.assertIn('SAMPLE SHOP', result)
        self.assertIn('01/08/2024', result)

    def test_parse_pdf_tables_to_dataframe_handles_bank_website_export_rows(self):
        bank_rows = [
            ['Transaction Date', 'Description', 'Debit', 'Credit'],
            ['01/08/2024', 'SAMPLE SHOP', '32.50', ''],
            ['02/08/2024', 'SAMPLE INCOME', '', '1800.00'],
        ]

        class FakePage:
            def extract_tables(self):
                return [bank_rows]

        class FakePdf:
            pages = [FakePage()]

        with patch('pdfplumber.open') as mock_open:
            mock_open.return_value.__enter__.return_value = FakePdf()
            df = module.parse_pdf_tables_to_dataframe(b'fake-bank-pdf')

        self.assertFalse(df.empty)
        self.assertIn('SAMPLE SHOP', df['Description'].values)
        self.assertIn('SAMPLE INCOME', df['Description'].values)

    def test_parse_sample_bank_text_statement_handles_multiline_transactions(self):
        sample_statement = '''
        Sample Bank Limited
        SAMPLE ACCOUNT Currency AUD Balance 1000.00
        Date Transaction Details Debits/Withdrawals Credits/Deposits Balance
        01 Jan EFTPOS VISA AUD TEST MERCHANT ALPHA 111111 6.00
        TEST LOCATION AU
        01JAN24 111111 08:51:24 TEST MERCHANT ALPHA 0.12 993.88
        02 Jan EFTPOS VISA AUD TEST MERCHANT BETA 222222 9.00
        TEST LOCATION AU
        02JAN24 222222 16:29:02 TEST MERCHANT BETA 0.11 984.88
        '''
        
        df = module.parse_bank_statement_text(sample_statement)
        
        # Verify we got transactions
        self.assertFalse(df.empty)
        self.assertGreater(len(df), 0)
        
        # Verify expected merchants are parsed
        descriptions = [d.lower() for d in df['Description'].values]
        self.assertTrue(any('test merchant alpha' in d for d in descriptions))
        self.assertTrue(any('test merchant beta' in d for d in descriptions))
        
        # Verify amounts are negative (expenses in this test)
        expenses = df[df['Category'] == 'Expense']
        self.assertTrue(all(expenses['Amount'] < 0))

    def test_parse_sample_bank_text_statement_detects_rtp_income_transfers(self):
        """Test that RTP transfers are correctly classified as income, not expenses."""
        sample_statement = '''
        Sample Bank Limited
        Date Transaction Details Debits/Withdrawals Credits/Deposits Balance
        01 Jan RTP NOTPROVIDED 20.00
        SAMPLETRANSFERREF20240101 MR
        01JAN24 11111 19:22:05 RTP TRANSFER 20.00 1020.00
        02 Jan RTP NOTPROVIDED 10.00
        SAMPLETRANSFERREF20240102 MR
        02JAN24 22222 10:15:30 RTP TRANSFER 10.00 1030.00
        03 Jan EFTPOS VISA AUD TEST MERCHANT 5.00
        TEST LOCATION AU
        03JAN24 33333 08:51:24 TEST MERCHANT 5.00 1025.00
        '''
        
        df = module.parse_bank_statement_text(sample_statement)
        
        # Verify we got transactions
        self.assertFalse(df.empty)
        
        # Verify RTP transactions are classified as Income and shown as a transfer-in entry.
        rtp_transactions = df[df['Category'] == 'Income']
        self.assertEqual(len(rtp_transactions), 2)
        self.assertTrue(all(rtp_transactions['Description'].str.contains('Transfer In|RTP', case=False, na=False)))
        self.assertTrue(all(rtp_transactions['Amount'] > 0))

        # Verify EFTPOS is still classified as Expense
        eftpos_transactions = df[df['Description'].str.contains('EFTPOS|TEST MERCHANT', case=False, na=False)]
        self.assertTrue(all(eftpos_transactions['Category'] == 'Expense'))
        self.assertTrue(all(eftpos_transactions['Amount'] < 0))

    def test_parse_sample_bank_text_statement_handles_split_rtp_amounts_in_5_column_layout(self):
        sample_statement = '''
        Sample Bank Limited
        Date                Description                      Debits/Withdrawals   Credits/Deposits   Balance
        01 Jan              RTP NOTPROVIDED
        SAMPLETRANSFER20240101000000000000000 MR
        TEST CUSTOMER
        01JAN2024 19:22:05
        25.00               125.00
        02 Jan              RTP NOTPROVIDED
        SAMPLETRANSFER20240102000000000000000 MR
        TEST CUSTOMER
        02JAN2024 10:15:30
        15.00               140.00
        '''

        df = module.parse_bank_statement_text(sample_statement)

        self.assertFalse(df.empty)
        self.assertEqual(len(df), 2)
        rtp_df = df[df['Category'] == 'Income']
        self.assertEqual(len(rtp_df), 2)
        self.assertTrue(all(rtp_df['Description'].str.contains('Transfer In|RTP', case=False, na=False)))
        self.assertEqual(rtp_df['Amount'].tolist(), [25.0, 15.0])


if __name__ == '__main__':
    unittest.main()


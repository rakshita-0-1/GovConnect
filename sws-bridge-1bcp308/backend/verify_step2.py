import sqlite3, translator, database

con = sqlite3.connect('bridge.db')
print('1. Tables:', [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")])
f = translator.to_legacy('FACTORIES', {'power_kw': 100, 'risk_category': 'Orange'})
print('2. Factories HP:', f)
print('3. Reverse:', translator.to_canonical('FACTORIES', f))
print('4. Affected:', translator.get_affected_departments(['power_kw']))

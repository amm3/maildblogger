# Database Configuration Notes

## Character Set and Collation

### Recommended Configuration

**Character Set:** `utf8mb4`
- Full UTF-8 support (4-byte characters)
- Required for international domain names (IDN)
- Handles emojis and all Unicode characters
- NEVER use `utf8` (MySQL's 3-byte subset)

**Collation:**

For **MySQL 5.7 and earlier:**
```sql
utf8mb4_unicode_ci
```
- Unicode Collation Algorithm
- Case-insensitive (user@DOMAIN.com = user@domain.com)
- Good international character sorting

For **MySQL 8.0+:**
```sql
utf8mb4_0900_ai_ci
```
- Based on Unicode 9.0 standard
- Accent-insensitive, case-insensitive
- Better performance and accuracy
- Recommended for new installations

### Check Your MySQL Version

```bash
mysql --version
```

Or in MySQL:
```sql
SELECT VERSION();
```

### Applying to Existing Table

If you created the table with utf8mb4_unicode_ci and want to upgrade (MySQL 8.0+ only):

```sql
ALTER TABLE mail_relay_log CONVERT TO CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
```

**Note:** This will rebuild the table and update all indexes. On large tables, this can take time.

## Why This Matters for Email Data

1. **Email addresses** - Can contain international characters (müller@example.de)
2. **Domain names** - IDN domains use Unicode (münchen.de)
3. **Message IDs** - May contain various encodings
4. **Hostnames** - International characters increasingly common
5. **Case insensitivity** - Essential for email (USER@domain.com = user@domain.com)

## Verification

Check your table's character set and collation:

```sql
SELECT 
    table_name,
    table_collation,
    table_comment
FROM information_schema.tables
WHERE table_schema = 'mail_tracking'
    AND table_name = 'mail_relay_log';
```

Check column-specific settings:

```sql
SELECT 
    column_name,
    character_set_name,
    collation_name
FROM information_schema.columns
WHERE table_schema = 'mail_tracking'
    AND table_name = 'mail_relay_log'
    AND character_set_name IS NOT NULL;
```

## Database-Level Settings

For new databases, set defaults:

```sql
CREATE DATABASE mail_tracking 
    CHARACTER SET utf8mb4 
    COLLATE utf8mb4_unicode_ci;  -- or utf8mb4_0900_ai_ci for MySQL 8.0+
```

## Performance Considerations

- **utf8mb4_unicode_ci** - Slightly slower, more accurate sorting
- **utf8mb4_general_ci** - Faster, less accurate (NOT recommended for email)
- **utf8mb4_0900_ai_ci** - Best of both worlds (MySQL 8.0+)

The performance difference is negligible for this use case (inserts + simple queries).

## Summary

✅ **Use what's in schema.sql:** `utf8mb4` + `utf8mb4_unicode_ci`  
✅ **MySQL 8.0+ users:** Optionally upgrade to `utf8mb4_0900_ai_ci`  
❌ **Never use:** `utf8`, `latin1`, or binary collations for email data

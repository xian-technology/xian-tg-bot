from starlette.responses import JSONResponse

from logging_setup import error_context
from plugin import TGBFPlugin


class Api(TGBFPlugin):

    async def init(self):
        await self.add_endpoint('/address/{telegram_id}', self.address)

    async def address(self, telegram_id: str):
        try:
            user_id = int(telegram_id)
        except ValueError:
            return self.answer(error='Invalid Telegram ID')

        sql = await self.get_resource('select_user.sql')
        rows = await self.exec_sql_global(sql, user_id)

        # Without success, data is the text of the error and not a list of rows
        if not rows['success']:
            return self.answer(error='Lookup failed')
        if not rows['data']:
            return self.answer(error='Unknown Telegram ID')
        try:
            return self.answer(address=(await self.get_wallet(user_id)).public_key)
        except Exception as e:
            self.log.bind(**error_context(e), handler='address').error('Address lookup failed')
            return self.answer(error='Lookup failed')

    def answer(self, *, address: str = '', error: str = ''):
        return JSONResponse(content={'error': error, 'success': not error, 'public_key': address})

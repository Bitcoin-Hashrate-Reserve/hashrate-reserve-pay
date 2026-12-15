export const short = {
  en_US: 'Takes XBT payments for the Bitcoin Hashrate Reserve shop',
  es_ES: 'Recibe pagos en XBT para la tienda Bitcoin Hashrate Reserve',
  de_DE: 'Nimmt XBT-Zahlungen für den Shop Bitcoin Hashrate Reserve an',
  pl_PL: 'Przyjmuje płatności XBT dla sklepu Bitcoin Hashrate Reserve',
  fr_FR:
    'Reçoit les paiements en XBT pour la boutique Bitcoin Hashrate Reserve',
}

export const long = {
  en_US:
    'The payment service behind hashrate-reserve.shop. It takes an order from the storefront, locks the XBT price, hands out one fresh address per order from a watch-only wallet in your own node, and marks the order paid once the payment confirms. It holds a public key only and can never send coins. Two interfaces: Shop Checkout, which the public reaches through StartTunnel, and Admin, your private screen for orders, stock and shipping. Not audited.',
  es_ES:
    'El servicio de pagos de hashrate-reserve.shop. Recibe un pedido de la tienda, fija el precio en XBT, entrega una dirección nueva por pedido desde un monedero de solo lectura en su propio nodo y marca el pedido como pagado cuando el pago se confirma. Solo guarda una clave pública y nunca puede enviar monedas. Dos interfaces: Shop Checkout, a la que el público llega mediante StartTunnel, y Admin, su pantalla privada para pedidos, existencias y envíos. Sin auditar.',
  de_DE:
    'Der Zahlungsdienst hinter hashrate-reserve.shop. Er nimmt eine Bestellung aus dem Shop entgegen, fixiert den XBT-Preis, vergibt pro Bestellung eine neue Adresse aus einer Watch-only-Wallet in Ihrem eigenen Node und markiert die Bestellung als bezahlt, sobald die Zahlung bestätigt ist. Er hält nur einen öffentlichen Schlüssel und kann niemals Coins senden. Zwei Oberflächen: Shop Checkout, die die Öffentlichkeit über StartTunnel erreicht, und Admin, Ihre private Seite für Bestellungen, Bestand und Versand. Nicht geprüft.',
  pl_PL:
    'Usługa płatności sklepu hashrate-reserve.shop. Przyjmuje zamówienie ze sklepu, blokuje cenę w XBT, wydaje jeden nowy adres na zamówienie z portfela tylko do podglądu w Twoim własnym węźle i oznacza zamówienie jako opłacone po potwierdzeniu płatności. Przechowuje wyłącznie klucz publiczny i nigdy nie może wysłać monet. Dwa interfejsy: Shop Checkout, dostępny publicznie przez StartTunnel, oraz Admin, Twój prywatny ekran zamówień, stanów magazynowych i wysyłek. Bez audytu.',
  fr_FR:
    'Le service de paiement de hashrate-reserve.shop. Il reçoit une commande de la boutique, fixe le prix en XBT, attribue une nouvelle adresse par commande depuis un portefeuille en lecture seule dans votre propre nœud et marque la commande comme payée une fois le paiement confirmé. Il ne détient qu’une clé publique et ne peut jamais envoyer de pièces. Deux interfaces : Shop Checkout, que le public atteint via StartTunnel, et Admin, votre écran privé pour les commandes, le stock et les expéditions. Non audité.',
}
